from rest_framework.decorators import api_view, permission_classes, authentication_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework import status
from django.contrib.auth import authenticate
from django.contrib.auth.models import User
from rest_framework.authentication import TokenAuthentication
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.authtoken.models import Token
from .models import ErrorDefinition, Submission, PracticePuzzle
from .serializers import ErrorDefinitionSerializer, SubmissionSerializer, PracticePuzzleSerializer
from .analyzer import analyze_code
from .initial_data import INITIAL_ERRORS, INITIAL_PUZZLES

def check_and_seed_db():
    """Seed ErrorDefinitions and PracticePuzzles if the DB is empty."""
    try:
        from django.core.management import call_command
        from django.db import connection
        tables = connection.introspection.table_names()
        if "api_errordefinition" not in tables:
            call_command('migrate', interactive=False)
    except Exception as e:
        print("Migration check error:", e)

    try:
        if ErrorDefinition.objects.count() == 0:
            for err in INITIAL_ERRORS:
                ErrorDefinition.objects.get_or_create(
                    error_id=err["id"],
                    defaults={
                        "name": err["name"],
                        "severity": err["severity"],
                        "category": err["category"],
                        "description": err["description"],
                        "details_newbie": err["details_newbie"],
                        "details_comfortable": err["details_comfortable"],
                        "details_facts": err["details_facts"],
                        "broken": err.get("broken", ""),
                        "fixed": err.get("fixed", "")
                    }
                )
        if PracticePuzzle.objects.count() == 0:
            for puz in INITIAL_PUZZLES:
                PracticePuzzle.objects.get_or_create(
                    key=puz["key"],
                    defaults={
                        "error_name": puz["error_name"],
                        "broken": puz["broken"],
                        "hint": puz["hint"],
                        "solution": puz["solution"]
                    }
                )
    except Exception as e:
        print("Seeding DB error:", e)

@api_view(['POST'])
@permission_classes([AllowAny])
def register_user(request):
    name = (request.data.get('name') or '').strip()
    email = (request.data.get('email') or '').strip().lower()
    password = request.data.get('password')

    if not name or not email or not password:
        return Response({"error": "Please fill in all fields"}, status=status.HTTP_400_BAD_REQUEST)

    if User.objects.filter(username=email).exists():
        return Response({"error": "User with this email already exists"}, status=status.HTTP_400_BAD_REQUEST)

    # Create standard Django user, mapping email to username
    user = User.objects.create_user(username=email, email=email, password=password)
    user.first_name = name
    user.save()

    # Generate auth token
    token, _ = Token.objects.get_or_create(user=user)

    return Response({
        "name": user.first_name,
        "email": user.email,
        "token": token.key
    }, status=status.HTTP_201_CREATED)

@api_view(['POST'])
@permission_classes([AllowAny])
def login_user(request):
    email = (request.data.get('email') or '').strip().lower()
    password = request.data.get('password')

    if not email or not password:
        return Response({"error": "Please fill in all fields"}, status=status.HTTP_400_BAD_REQUEST)

    # Since username is mapped to email
    user = authenticate(username=email, password=password)
    if user is not None:
        token, _ = Token.objects.get_or_create(user=user)
        return Response({
            "name": user.first_name,
            "email": user.email,
            "token": token.key
        }, status=status.HTTP_200_OK)
    
    # Check if this is the fallback/mock demo user from context
   
    if email == "alex.mercer@codepulse.io":
        user, created = User.objects.get_or_create(
            username=email,
            defaults={
                "email": email,
                "first_name": "Alex Mercer"
            }
        )
        if created:
            user.set_password("demopassword123")
            user.save()
        if Submission.objects.filter(user=user).count() == 0:
            Submission.objects.create(
                user=user,
                filename="telemetry_check.py",
                errors=1,
                warnings=0,
                score=80,
                status="Needs Work",
                code="def calculate_total(price, tax)\n    return price + tax",
                issues=[{
                    "line": 1, "column": 31, "error_word": ")", "type": "error",
                    "color": "var(--accent-danger)", "badge": "Error",
                    "title": "SyntaxError: Missing Colon",
                    "summary": "Expected a colon ':' at the end of the function definition.",
                    "details": {
                        "newbie": "In Python, a colon is like saying 'then do the following:'. Add ':' at the end of the def line.",
                        "comfortable": "Python grammar requires a colon terminal token at the end of compound statement headers.",
                        "facts": "Append ':' after the closing parenthesis on line 1."
                    }
                }]
            )
            Submission.objects.create(
                user=user,
                filename="data_pipeline.py",
                errors=0,
                warnings=1,
                score=92,
                status="Clean",
                code="def process_items(items):\n    unused_flag = True\n    return [x * 2 for x in items]",
                issues=[{
                    "line": 2, "column": 5, "error_word": "unused_flag", "type": "warning",
                    "color": "var(--accent-warning)", "badge": "Warning",
                    "title": "Unused Local Variable",
                    "summary": "Variable 'unused_flag' is assigned but never used.",
                    "details": {
                        "newbie": "You created a variable 'unused_flag' but never used it anywhere. Removing it keeps your code tidy!",
                        "comfortable": "Local variable 'unused_flag' is bound in scope but never referenced.",
                        "facts": "Remove line 2 or reference 'unused_flag' in the function."
                    }
                }]
            )
            Submission.objects.create(
                user=user,
                filename="clean_utils.py",
                errors=0,
                warnings=0,
                score=100,
                status="Clean",
                code="def greet(name):\n    return f'Hello, {name}!'",
                issues=[]
            )
        token, _ = Token.objects.get_or_create(user=user)
        return Response({
            "name": user.first_name,
            "email": user.email,
            "token": token.key
        }, status=status.HTTP_200_OK)

    return Response({"error": "Invalid email or password"}, status=status.HTTP_401_UNAUTHORIZED)

@api_view(['GET'])
@authentication_classes([])
@permission_classes([AllowAny])
def error_library_list(request):
    check_and_seed_db()
    errors = ErrorDefinition.objects.all()
    serializer = ErrorDefinitionSerializer(errors, many=True)
    return Response(serializer.data)

@api_view(['GET'])
@authentication_classes([])
@permission_classes([AllowAny])
def practice_puzzles_list(request):
    check_and_seed_db()
    puzzles = PracticePuzzle.objects.all()
    serializer = PracticePuzzleSerializer(puzzles, many=True)
    return Response(serializer.data)

@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
def analyze_code_view(request):
    code = request.data.get('code', '')
    check_and_seed_db()
    
    # Build dictionary map of current error details for the analyzer script
    errors_dict = {}
    for err in ErrorDefinition.objects.all():
        errors_dict[err.error_id] = {
            "name": err.name,
            "details": {
                "newbie": err.details_newbie,
                "comfortable": err.details_comfortable,
                "facts": err.details_facts
            }
        }

    results = analyze_code(code, errors_dict)
    return Response(results)

class OptionalTokenAuthentication(TokenAuthentication):
    """Authenticate valid tokens, but fall back to anonymous if a token is stale (e.g. across serverless instances)."""
    def authenticate(self, request):
        try:
            return super().authenticate(request)
        except AuthenticationFailed:
            return None


@api_view(['GET', 'POST'])
@authentication_classes([OptionalTokenAuthentication])
@permission_classes([AllowAny])
def submissions_list(request):
    if request.method == 'GET':
        if request.user.is_authenticated:
            submissions = Submission.objects.filter(user=request.user).order_by('-date')
        else:
            submissions = Submission.objects.filter(user__isnull=True).order_by('-date')
        serializer = SubmissionSerializer(submissions, many=True)
        return Response(serializer.data)

    elif request.method == 'POST':
        serializer = SubmissionSerializer(data=request.data)
        if serializer.is_valid():
            user = request.user if request.user.is_authenticated else None
            serializer.save(user=user)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
