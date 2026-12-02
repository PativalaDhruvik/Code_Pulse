import builtins
import os
import urllib.request
import json
import logging
import ast
from django.conf import settings

logger = logging.getLogger(__name__)

# List of all 19 Error Library titles in CodePulse
KNOWN_LIBRARY_ERRORS = [
    "Unused Local Variable",
    "SyntaxError: Missing Colon",
    "IndentationError: Mismatched Blocks",
    "NameError: Undefined Variable",
    "Shadowing Builtin Name",
    "ZeroDivisionError Risk",
    "Mutable Default Argument",
    "Unreachable Code",
    "TypeError: Operation Mismatch",
    "Infinite Loop Risk",
    "Excessive Block Nesting",
    "Deprecated Syntax Warning",
    "Implicit None Return Value",
    "Redundant Boolean Comparison",
    "Duplicate Library Import"
]

def extract_error_word(line_text, column=None):
    """Helper to pinpoint the exact token/word where the error cursor is located in a code line."""
    if not line_text:
        return ""
    line_str = line_text.strip("\r\n")
    if not line_str:
        return ""

    if column is not None and column > 0:
        col_idx = min(max(0, column - 1), len(line_str) - 1)
        # If character at col_idx is alphanumeric or '_'
        if line_str[col_idx].isalnum() or line_str[col_idx] == '_':
            start = col_idx
            while start > 0 and (line_str[start - 1].isalnum() or line_str[start - 1] == '_'):
                start -= 1
            end = col_idx
            while end < len(line_str) - 1 and (line_str[end + 1].isalnum() or line_str[end + 1] == '_'):
                end += 1
            return line_str[start:end + 1]
        
        # If character is punctuation/operator
        if not line_str[col_idx].isspace():
            return line_str[col_idx]

        # If whitespace, check immediately left
        left_part = line_str[:col_idx].rstrip()
        if left_part:
            words = [w.strip("():,") for w in left_part.split() if w.strip("():,")]
            if words:
                return words[-1]

    # Fallback to last token in line
    words = [w.strip("():,") for w in line_str.split() if w.strip("():,")]
    return words[-1] if words else line_str.strip()


def _run_ast_static_checks(tree):
    """Deterministic AST fallback checks when the LLM is unavailable."""
    issues = []
    seen_imports = set()
    builtin_names = set(dir(builtins)) | {"True", "False", "None"}

    for node in ast.walk(tree):
        # ZeroDivisionError Risk
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Div, ast.FloorDiv, ast.Mod)):
            if isinstance(node.right, ast.Constant) and node.right.value == 0:
                issues.append({
                    "line": node.lineno,
                    "column": node.col_offset + 1,
                    "error_word": "0",
                    "type": "error",
                    "title": "ZeroDivisionError Risk",
                    "summary": "Division or modulo by literal zero will raise ZeroDivisionError at runtime."
                })

        # Mutable Default Argument
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for default in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
                if isinstance(default, (ast.List, ast.Dict, ast.Set)):
                    issues.append({
                        "line": default.lineno,
                        "column": default.col_offset + 1,
                        "error_word": "[]" if isinstance(default, ast.List) else "{}",
                        "type": "warning",
                        "title": "Mutable Default Argument",
                        "summary": f"Function '{node.name}' uses a mutable default argument shared across calls."
                    })

        # Redundant Boolean Comparison
        if isinstance(node, ast.Compare):
            if any(isinstance(op, (ast.Eq, ast.NotEq)) for op in node.ops):
                for comp in [node.left] + list(node.comparators):
                    if isinstance(comp, ast.Constant) and isinstance(comp.value, bool):
                        issues.append({
                            "line": comp.lineno,
                            "column": comp.col_offset + 1,
                            "error_word": str(comp.value),
                            "type": "warning",
                            "title": "Redundant Boolean Comparison",
                            "summary": f"Redundant comparison to '{comp.value}'; use truthiness directly."
                        })
                        break

        # Duplicate Library Import
        if isinstance(node, ast.Import):
            for alias in node.names:
                key = alias.asname or alias.name
                if key in seen_imports:
                    issues.append({
                        "line": node.lineno,
                        "column": node.col_offset + 1,
                        "error_word": alias.name,
                        "type": "warning",
                        "title": "Duplicate Library Import",
                        "summary": f"Module '{alias.name}' is imported more than once."
                    })
                seen_imports.add(key)

        # Unreachable Code inside block bodies
        for body_attr in ("body", "orelse", "finalbody"):
            stmts = getattr(node, body_attr, None)
            if isinstance(stmts, list):
                terminated = False
                for stmt in stmts:
                    if terminated:
                        issues.append({
                            "line": stmt.lineno,
                            "column": stmt.col_offset + 1,
                            "type": "warning",
                            "title": "Unreachable Code",
                            "summary": "This statement will never execute because control flow already exited."
                        })
                        break
                    if isinstance(stmt, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
                        terminated = True

    # Module-level undefined variable check
    defined = set(builtin_names)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined.add(node.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                defined.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                defined.add(alias.asname or alias.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                for sub in ast.walk(target):
                    if isinstance(sub, ast.Name):
                        defined.add(sub.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            defined.add(node.target.id)
        elif isinstance(node, ast.For):
            for sub in ast.walk(node.target):
                if isinstance(sub, ast.Name):
                    defined.add(sub.id)

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load) and sub.id not in defined:
                issues.append({
                    "line": sub.lineno,
                    "column": sub.col_offset + 1,
                    "error_word": sub.id,
                    "type": "error",
                    "title": "NameError: Undefined Variable",
                    "summary": f"Name '{sub.id}' is not defined in this scope."
                })

    # Unused local variables inside functions
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            assigned = {}
            loaded = set()
            for sub in ast.walk(node):
                if isinstance(sub, ast.Name):
                    if isinstance(sub.ctx, ast.Store) and not sub.id.startswith("_"):
                        assigned.setdefault(sub.id, (sub.lineno, sub.col_offset + 1))
                    elif isinstance(sub.ctx, ast.Load):
                        loaded.add(sub.id)
            for var_name, (ln, col) in assigned.items():
                if var_name not in loaded:
                    issues.append({
                        "line": ln,
                        "column": col,
                        "error_word": var_name,
                        "type": "warning",
                        "title": "Unused Local Variable",
                        "summary": f"Local variable '{var_name}' is assigned but never used."
                    })

    return issues


# Purpose: Main diagnostics engine that combines Python AST for syntax validation and Gemini LLM for code analysis.
def analyze_code_with_ast_and_gemini(code, error_definitions=None):
    if not code or not code.strip():
        return {
            "code": code,
            "errors": 0,
            "warnings": 0,
            "score": 100,
            "status": "Clean",
            "issues": []
        }

    known_titles = KNOWN_LIBRARY_ERRORS
    if error_definitions:
        known_titles = [v["name"] for v in error_definitions.values() if "name" in v]

    api_key = getattr(settings, "GEMINI_API_KEY", "") or os.environ.get("GEMINI_API_KEY", "")
    models_to_try = ["gemini-flash-lite-latest", "gemini-3.8-flash", "gemini-flash-latest"]

    system_prompt = f"""You are an expert Python code diagnostic tool.
Analyze the provided Python code for ALL syntax errors, indentation errors, invalid statements, undefined variables, type mismatches, logic bugs, and style issues.

Here is the list of Error Library Titles in our database:
{json.dumps(known_titles, indent=2)}

Return a JSON object with this EXACT structure:
{{
  "errors": <integer count of errors>,
  "warnings": <integer count of warnings>,
  "score": <calculated score from 0 to 100>,
  "status": "<'Needs Work' if errors > 0 else 'Clean'>",
  "issues": [
    {{
      "line": <1-based line number (integer)>,
      "column": <1-based column position where error starts (integer)>,
      "error_word": "<exact erroneous variable/keyword/token in the line e.g. 'item_name', 'threshold', ':'>",
      "type": "<'error' or 'warning'>",
      "title": "<Exact Error Title e.g. 'SyntaxError: invalid syntax' or one of the Error Library Titles>",
      "in_library": <true if title matches an Error Library Title, false otherwise>,
      "summary": "<Concise 1-sentence summary of the issue>",
      "details": {{
        "newbie": "<Beginner explanation / plain-English analogy>",
        "comfortable": "<Technical explanation / engineering depth>",
        "facts": "<Direct code fix / solution steps>"
      }}
    }}
  ]
}}

CRITICAL RULES:
1. Thoroughly inspect EVERY line of code for invalid Python syntax, loose keywords (like standalone 'hello' or 'def'), broken indentation, missing colons, undefined variables, etc.
2. Provide exact line number, column cursor offset, and error_word for every issue.
3. If an issue matches one of the Error Library Titles, set in_library to true and use or adapt the library terminology.
4. If an issue is NOT in the Error Library Titles, set in_library to false, and STILL PROVIDE helpful, distinct 'newbie', 'comfortable', and 'facts' explanations tailored to that exact error. NEVER return 'This error is not mentioned in errorlibrary'.
5. Output valid raw JSON matching the schema.
"""

    payload = {
        "contents": [
            {"role": "user", "parts": [{"text": f"{system_prompt}\n\nCode to analyze:\n```python\n{code}\n```"}]}
        ],
        "generationConfig": {
            "responseMimeType": "application/json"
        }
    }

    ai_result = None
    if api_key:
        for model_name in models_to_try:
            try:
                model_url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
                req = urllib.request.Request(
                    model_url,
                    data=json.dumps(payload).encode('utf-8'),
                    headers={'Content-Type': 'application/json'}
                )
                with urllib.request.urlopen(req, timeout=30) as resp:
                    res = json.loads(resp.read().decode('utf-8'))
                    text_content = res['candidates'][0]['content']['parts'][0]['text'].strip()
                    if text_content.startswith("```"):
                        lines = text_content.splitlines()
                        if lines and lines[0].startswith("```"):
                            lines = lines[1:]
                        if lines and lines[-1].startswith("```"):
                            lines = lines[:-1]
                        text_content = "\n".join(lines).strip()
                    ai_result = json.loads(text_content)
                    if ai_result:
                        break
            except Exception as e:
                logger.error("Gemini API call error with %s: %s", model_name, e)

    code_lines = code.splitlines()

    # Backup Python AST parser to catch syntax errors if AI failed or missed a line
    ast_issue = None
    ast_extra_issues = []
    try:
        parsed_tree = ast.parse(code)
        if not ai_result:
            ast_extra_issues = _run_ast_static_checks(parsed_tree)
    except SyntaxError as e:
        err_msg = e.msg or "invalid syntax"
        err_line = e.lineno or 1
        err_column = e.offset or 1
        err_text = e.text or (code_lines[err_line - 1] if 0 <= err_line - 1 < len(code_lines) else "")
        error_word = extract_error_word(err_text, err_column)
        ast_title = f"SyntaxError: {err_msg}"
        ast_summary = f"Syntax error near '{error_word}' on line {err_line}: {err_msg}."
        ast_newbie = f"Python was reading your code and got stuck at line {err_line} near '{error_word}'. The syntax rule wasn't followed, so Python cannot execute this line."
        ast_comfortable = f"Python parser encountered an ungrammatical token sequence at line {err_line}, offset {err_column} ('{error_word}'): {err_msg}."
        ast_facts = f"Inspect line {err_line} at column {err_column} and correct the syntax around '{error_word}' ({err_msg})."
        ast_issue = {
            "line": err_line,
            "column": err_column,
            "error_word": error_word,
            "type": "error",
            "title": ast_title,
            "summary": ast_summary,
            "details": {
                "newbie": ast_newbie,
                "comfortable": ast_comfortable,
                "facts": ast_facts
            }
        }

    raw_issues = ai_result.get("issues", []) if ai_result else ast_extra_issues

    if ast_issue and not any(i.get("line") == ast_issue["line"] for i in raw_issues):
        raw_issues.insert(0, ast_issue)

    # Hydrates 3-Tier Educational Explanations & Error Cursor Word
    formatted_issues = []
    for issue in raw_issues:
        title = issue.get("title", "SyntaxError: invalid syntax")
        line = issue.get("line", 1)
        column = issue.get("column", 1)
        error_word = issue.get("error_word") or issue.get("word")

        line_code = code_lines[line - 1] if 0 <= line - 1 < len(code_lines) else ""
        if not error_word:
            error_word = extract_error_word(line_code, column)

        issue_type = issue.get("type", "error").lower()
        is_error = issue_type == "error"

        matched_library = None
        for known_title in known_titles:
            if known_title.lower() in title.lower() or title.lower() in known_title.lower():
                matched_library = known_title
                break

        summary = issue.get("summary") or f"{title} on line {line}."
        details = issue.get("details", {})
        newbie = details.get("newbie") if isinstance(details, dict) else str(details or "")
        comfortable = details.get("comfortable") if isinstance(details, dict) else str(details or "")
        facts = details.get("facts") if isinstance(details, dict) else str(details or "")

        if matched_library:
            title = matched_library
            if error_definitions:
                for eid, edef in error_definitions.items():
                    if edef.get("name") == matched_library:
                        def_details = edef.get("details", {})
                        if def_details.get("newbie"):
                            newbie = def_details.get("newbie")
                        if def_details.get("comfortable"):
                            comfortable = def_details.get("comfortable")
                        if def_details.get("facts"):
                            facts = def_details.get("facts")
                        break

        # Fallback if any explanation tier is missing or generic placeholder
        if not newbie or "not mentioned" in newbie.lower():
            newbie = f"Python encountered an issue with '{error_word}' on line {line}. This usually means Python was expecting something different here."
        if not comfortable or "not mentioned" in comfortable.lower():
            comfortable = f"Grammar/Runtime anomaly on line {line}, column {column}: '{error_word}' triggered {title}."
        if not facts or "not mentioned" in facts.lower():
            facts = f"Check line {line} around '{error_word}' and adjust according to Python syntax specifications."

        formatted_issues.append({
            "line": line,
            "column": column,
            "error_word": error_word,
            "type": issue_type,
            "color": "var(--accent-danger)" if is_error else "var(--accent-warning)",
            "badge": "Error" if is_error else "Warning",
            "title": title,
            "summary": summary,
            "details": {
                "newbie": newbie,
                "comfortable": comfortable,
                "facts": facts
            }
        })
# for calculating the Score
    errors_count = len([i for i in formatted_issues if i["type"] == "error"])
    warnings_count = len([i for i in formatted_issues if i["type"] == "warning"])
    score = max(0, 100 - (errors_count * 20 + warnings_count * 10))
    status = "Needs Work" if errors_count > 0 else "Clean"

    return {
        "code": code,
        "errors": errors_count,
        "warnings": warnings_count,
        "score": score,
        "status": status,
        "issues": formatted_issues
    }
# for return the data
def analyze_code(code, error_definitions=None):
    return analyze_code_with_ast_and_gemini(code, error_definitions)
