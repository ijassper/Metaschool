from django.db.models import Count, Q  # 다중 필터 기능 및 대시보드 집계
from datetime import datetime, time, timedelta
from django.urls import reverse, reverse_lazy
from django.http import FileResponse, Http404, JsonResponse, HttpResponse  # 검색 기능을 위해 필요, API 응답을 위해 필요
from django.conf import settings
from django.views import generic
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie    # API 뷰에서 CSRF 예외 처리를 위해 필요
from django.views.decorators.cache import never_cache
from django.shortcuts import render, redirect, get_object_or_404 # 리다이렉트 및 객체 가져오기
from django.contrib.auth import login, logout as auth_logout, update_session_auth_hash  # 자동 로그인을 위해 필요, 비밀번호 변경 후 세션 유지 위해 필요
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.views.decorators.http import require_POST
from django.contrib import messages  # 알림 메시지(성공/실패)를 위해 필요
from django.contrib.auth.hashers import make_password  # 비밀번호 암호화
from django.db import transaction   # 트랜잭션 처리를 위해 필요
from django.contrib.auth.forms import AuthenticationForm, PasswordChangeForm    # 로그인 폼 (필요 시 사용), 비밀번호 변경 폼
from django.contrib.auth import authenticate,login as auth_login
from django.contrib.sessions.models import Session # 로그인 처리 함수 (회원가입 후 자동 로그인 위해 필요)
from django.middleware.csrf import get_token, rotate_token
from django.utils import timezone
from django.utils.dateparse import parse_datetime
import requests
import random
import logging
from activities.views import get_form_config
import openai
import io
import json
from pathlib import Path
import pandas as pd  # 엑셀 처리를 위해 필요
from openpyxl import Workbook   # 엑셀 파일 생성 및 조작을 위해 필요
from .forms import CustomUserCreationForm, StudentForm, UserUpdateForm, CustomAuthenticationForm, LOGIN_TABS, expected_login_tab  # 회원가입 폼, 학생 등록 폼, 사용자 정보 수정 폼, 로그인 폼
from .models import Student, CustomUser, School, Persona # 학교 모델 가져오기
from .models import SystemConfig, PromptCategory, PromptLengthOption, PromptTemplate # AI 생성기 관련 모델 가져오기
from .decorators import teacher_required    # 교사 전용 접근 제어 데코레이터
from activities.models import (  # 평가관리, 학생, 답안 모델 가져오기
    Activity, Student, Answer, ActivityStudentScore, AttendanceReport, AttendanceReportFolder, CourseNotebook,
    ProctorSession, ProctorSnapshot,
)
from activities.views.main_views import get_accessible_students, get_student_tree
from activities.proctor_retention import get_cleanup_status, schedule_cleanup_after_admin_login
from activities.proctor_storage import get_proctor_storage_report

logger = logging.getLogger(__name__)

FORCED_AI_ANALYSIS_MODEL = 'gpt-4o-mini'


def _should_trigger_proctor_cleanup(user):
    return bool(
        getattr(user, 'is_superuser', False)
        or getattr(user, 'role', None) == CustomUser.Role.ADMIN
    )


def _notify_admin_storage_risk(request):
    """Show server-capacity warnings only to the system administrator."""
    report = get_proctor_storage_report()
    used_percent = report.get('used_percent')
    if report.get('level') == 'blocked':
        if used_percent is None:
            messages.error(
                request,
                '감독 화면 저장공간을 확인할 수 없습니다. 안전을 위해 새 화면 저장이 중단됩니다. 시스템 설정 센터를 확인해 주세요.',
            )
        else:
            messages.error(
                request,
                f'서버 웹 저장공간 사용률이 {used_percent}%입니다. 감독 화면 저장 보호가 작동 중이므로 즉시 기록 정리 또는 용량 증설이 필요합니다.',
            )
    elif report.get('level') == 'warning':
        messages.warning(
            request,
            f'서버 웹 저장공간 사용률이 {used_percent}%입니다. 90%부터 감독 화면 저장이 중단되므로 용량을 점검해 주세요.',
        )


def _android_student_apk_path():
    configured_path = Path(settings.ANDROID_STUDENT_APK_PATH)
    if configured_path.is_file():
        return configured_path

    # 개발 PC에서는 가장 최근 디버그 APK로 설치 화면을 바로 점검할 수 있습니다.
    if settings.DEBUG:
        debug_apk = settings.BASE_DIR / 'android-student' / 'app' / 'build' / 'outputs' / 'apk' / 'debug' / 'app-debug.apk'
        if debug_apk.is_file():
            return debug_apk
    return None


def _can_access_student_app_center(user):
    return getattr(user, 'role', None) in {
        CustomUser.Role.TEACHER,
        CustomUser.Role.LEADER,
        CustomUser.Role.ADMIN,
    }


@login_required
def student_app_install(request):
    if not _can_access_student_app_center(request.user):
        messages.error(request, '접근 권한이 없습니다.')
        return redirect('dashboard')

    apk_path = _android_student_apk_path()
    download_url = request.build_absolute_uri(reverse('student_app_download'))
    return render(request, 'accounts/student_app_install.html', {
        'apk_available': apk_path is not None,
        'apk_size_mb': f'{apk_path.stat().st_size / (1024 * 1024):.1f}' if apk_path else None,
        'app_version': settings.ANDROID_STUDENT_APP_VERSION,
        'download_url': download_url,
    })


def student_app_download(request):
    apk_path = _android_student_apk_path()
    if apk_path is None:
        raise Http404('학생 앱 설치 파일이 아직 준비되지 않았습니다.')
    return FileResponse(
        apk_path.open('rb'),
        as_attachment=True,
        filename=f'ingrid-student-{settings.ANDROID_STUDENT_APP_VERSION}.apk',
        content_type='application/vnd.android.package-archive',
    )


def student_app_qr(request):
    if _android_student_apk_path() is None:
        raise Http404('학생 앱 설치 파일이 아직 준비되지 않았습니다.')

    import qrcode
    import qrcode.image.svg

    download_url = request.build_absolute_uri(reverse('student_app_download'))
    qr_image = qrcode.make(download_url, image_factory=qrcode.image.svg.SvgPathImage, box_size=8, border=2)
    output = io.BytesIO()
    qr_image.save(output)
    return HttpResponse(output.getvalue(), content_type='image/svg+xml')


@never_cache
def student_app_version(request):
    """Android 앱이 로그인 전에 호출하는 공개 버전 정보입니다."""
    retry = request.headers.get('X-Version-Retry', '')
    if retry in {'timeout_connect', 'timeout_response', 'dns', 'network', 'invalid_response',
                 'http_408', 'http_429', 'http_500', 'http_502', 'http_503', 'http_504'}:
        logger.warning('student_version_retry reason=%s', retry)
    return JsonResponse({
        'version_code': settings.ANDROID_STUDENT_APP_VERSION_CODE,
        'version_name': settings.ANDROID_STUDENT_APP_VERSION,
        'minimum_version_code': settings.ANDROID_STUDENT_MIN_VERSION_CODE,
        'minimum_version_name': settings.ANDROID_STUDENT_MIN_VERSION,
        'download_url': request.build_absolute_uri(reverse('student_app_download')),
        'apk_available': _android_student_apk_path() is not None,
    })


def student_app_update_required(request):
    return render(request, 'accounts/student_app_update_required.html', {
        'current_version': getattr(request, 'ingrid_android_version', '확인 불가'),
        'minimum_version': settings.ANDROID_STUDENT_MIN_VERSION,
        'latest_version': settings.ANDROID_STUDENT_APP_VERSION,
        'apk_available': _android_student_apk_path() is not None,
        'external_download_url': settings.ANDROID_STUDENT_EXTERNAL_DOWNLOAD_URL,
    })


def can_manage_students(user):
    return bool(
        getattr(user, "is_approved", False)
        and (
            getattr(user, "is_representative", False)
            or getattr(user, "role", None) in ["LEADER", "ADMIN"]
            or getattr(user, "is_superuser", False)
        )
    )


def can_manage_teachers(user):
    return bool(
        getattr(user, "role", None) == CustomUser.Role.ADMIN
        or (
            getattr(user, "is_approved", False)
            and getattr(user, "is_representative", False)
            and getattr(user, "school_id", None)
        )
    )

# 로그인 유지 기능이 포함된 커스텀 로그인 함수
@csrf_exempt
@ensure_csrf_cookie
@never_cache
def login_view(request):
    # 로그인 화면 진입 및 캐시 복원 시 사용할 최신 CSRF 쿠키를 강제로 발행합니다.
    get_token(request)

    # 이미 로그인된 상태라면 대시보드로 보냄
    if request.user.is_authenticated:
        return redirect('dashboard')

    if request.method == 'POST':
        # 1. 폼에서 아이디(username)와 비번(password) 가져오기
        username = request.POST.get('username')
        password = request.POST.get('password')
        # login.html의 <input type="checkbox" name="remember_me"> 확인
        remember_me = request.POST.get('remember_me')
        login_type = request.POST.get('login_type') # 'teacher' 또는 'student' 가져오기

        # 화면 표시와 무관하게 서버에서 탭 값의 유효성을 확인한다.
        if login_type not in LOGIN_TABS:
            return render(request, 'registration/login.html', {
                'error_message': '로그인 유형을 확인할 수 없습니다. 학생 또는 교사 탭을 선택한 뒤 다시 시도해 주세요.',
                'error_code': 'INVALID_LOGIN_TYPE',
                'login_type': 'student',
            })

        # 2. 아이디가 DB에 존재하는지 먼저 확인
        user_exists = CustomUser.objects.filter(username=username).exists()

        # 3. 실제 인증 시도
        user = authenticate(request, username=username, password=password)

        if user is not None:
            # 인증 성공 후에도 계정 역할과 선택한 탭이 일치해야만 세션을 만든다.
            expected_tab = expected_login_tab(user)
            if expected_tab == 'teacher' and login_type != expected_tab:
                return render(request, 'registration/login.html', {
                    'error_message': "이 계정은 [선생님] 전용 계정입니다.<br>'교사' 탭을 선택 후 로그인해 주세요.",
                    'error_code': "ROLE_MISMATCH_TEACHER",
                    'login_type': login_type,
                })
            if expected_tab == 'student' and login_type != expected_tab:
                return render(request, 'registration/login.html', {
                    'error_message': "이 계정은 [학생] 전용 계정입니다.<br>'학생' 탭을 선택 후 로그인해 주세요.",
                    'error_code': "ROLE_MISMATCH_STUDENT",
                    'login_type': login_type,
                })
            if expected_tab is None:
                return render(request, 'registration/login.html', {
                    'error_message': '계정 유형을 확인할 수 없습니다. 관리자에게 문의해 주세요.',
                    'error_code': 'UNKNOWN_ACCOUNT_ROLE',
                    'login_type': login_type,
                })

            # 모든 검증 통과 시 로그인 처리
            auth_login(request, user) # 실제 로그인 수행
            request.session.cycle_key()
            rotate_token(request)
            # rotate_token()으로 변경된 secret을 응답 쿠키에 즉시 반영합니다.
            get_token(request)
            
            # --- [로그인 유지 로직 시작] ---
            if remember_me:
                # 체크박스 선택 시: 2주(1,209,600초) 동안 세션 유지
                request.session.set_expiry(1209600)
            else:
                # 선택 안 할 시: 브라우저를 닫으면 로그아웃
                request.session.set_expiry(0)
            # --- [로그인 유지 로직 끝] ---
            
            if user.is_student:
                current_session_key = request.session.session_key
                with transaction.atomic():
                    locked_user = CustomUser.objects.select_for_update().get(pk=user.pk)
                    previous_session_key = locked_user.current_session_key

                    if previous_session_key and previous_session_key != current_session_key:
                        Session.objects.filter(session_key=previous_session_key).delete()

                    locked_user.current_session_key = current_session_key
                    locked_user.save(update_fields=['current_session_key'])
            
            if user.role != 'STUDENT':
                if user.approval_status == CustomUser.ApprovalStatus.DENIED:
                    messages.error(request, "대표 교사가 승인을 거절했습니다. 내 정보 수정에서 학교 정보를 확인한 뒤 승인을 재요청하세요.")
                    return redirect('/accounts/profile-settings/?tab=profile')
                if user.approval_status == CustomUser.ApprovalStatus.PENDING or not user.is_approved:
                    messages.warning(request, "승인 대기 중입니다. 대표 교사의 승인 후 교사 전용 기능을 사용할 수 있습니다.")

            # 컨테이너 호스팅에 cron이 없어도 최고관리자 로그인 시 하루 한 번
            # 감독 기록 보관기간 정리를 백그라운드에서 실행합니다.
            if _should_trigger_proctor_cleanup(user):
                schedule_cleanup_after_admin_login()
                _notify_admin_storage_risk(request)

            return redirect('dashboard')
        else:
            # [인증 실패 로직] 원인 분석 로직
            if user_exists:
                # 아이디는 있는데 인증에 실패했다면? -> 비밀번호가 틀린 것
                error_message = "비밀번호가 일치하지 않습니다. 다시 확인해 주세요."
                error_code = "INVALID_PASSWORD"
            else:
                # 아이디 자체가 없다면?
                error_message = "존재하지 않는 아이디입니다. 회원가입을 먼저 진행해 주세요."
                error_code = "USER_NOT_FOUND"
            
            # 템플릿에 에러 메시지와 코드를 보냄
            return render(request, 'registration/login.html', {
                'error_message': error_message,
                'error_code': error_code,
                'login_type': login_type    # 선택한 탭 정보도 함께 보내서 탭 유지
            })
    else:
        form = CustomAuthenticationForm()
    
    # login.html 템플릿을 사용하여 로그인 화면을 보여줌
    return render(request, 'registration/login.html', {'form': form})

@login_required
def logout_view(request):
    user = request.user
    if user.role == 'TEACHER':
        from activities.proctor_lifecycle import end_teacher_capture
        end_teacher_capture(user)
    if user.is_student and user.current_session_key == request.session.session_key:
        user.current_session_key = None
        user.save(update_fields=['current_session_key'])
    auth_logout(request)
    return redirect('login')

# dashboard
@login_required
def dashboard(request):
    # 로그인한 사용자 정보 가져오기
    user = request.user
    context = {}
    print(f"--- DASHBOARD 진입: {user.name} (Role: {user.role}) ---", flush=True)
    # ---- 학생(STUDENT) 로직 ----
    if user.role == 'STUDENT':
        print(f"DEBUG: {user.name}님은 학생 로직으로 진입합니다.", flush=True)
        student_profile = Student.objects.filter(email=user.email).first()
                
        if not student_profile:
            student_profile = getattr(user, 'student', None)

        if student_profile:
            # 1. 나에게 배정된 모든 활성화된 평가 가져오기
            # .select_related() 등을 사용하여 성능 최적화 권장
            activity_candidates = Activity.objects.filter(target_students=student_profile).order_by('-created_at')
            Activity.sync_scheduled_states(activity_candidates)
            activities_list = [activity for activity in activity_candidates if activity.is_viewable]
            
            # 완료된 개수를 세기 위한 변수 초기화
            completed_count = 0 

            # 2. 개별 활동 데이터 매핑 (답변 객체 및 제출 여부)
            now = timezone.now()
            score_by_activity = dict(
                ActivityStudentScore.objects.filter(
                    student=student_profile,
                    activity__in=activities_list,
                ).values_list('activity_id', 'score')
            )
            answers_by_activity = {
                answer.question.activity_id: answer
                for answer in Answer.objects.filter(
                    student=student_profile,
                    question__activity__in=activities_list,
                ).select_related('question').prefetch_related(
                    'feedback_results',
                    'submission_revisions__feedback_sessions',
                    'submission_revisions__feedback_results',
                )
            }
            for activity in activities_list:
                # 4대 상태 로직을 위한 정밀 매칭
                ans = answers_by_activity.get(activity.id)
                activity.my_answer = ans
                activity.has_submitted = bool(ans and ans.submitted_at)
                # 학생 대시보드에는 미채점도 0점으로 일관되게 표시합니다.
                activity.student_score = score_by_activity.get(
                    activity.id,
                    ans.score if ans and ans.score is not None else 0,
                )
                activity.dashboard_state = activity.get_student_exam_state(ans)
                activity.can_enter_exam = activity.can_student_enter(ans)
                # 답안이 없더라도 예약 전이거나 마감된 활동은 수행할 수 없으므로
                # 신규 우선순위에 포함하지 않습니다.
                activity.is_new = ans is None and activity.can_enter_exam
                activity.has_new_feedback = bool(
                    ans and any(
                        feedback.is_published and not feedback.is_read
                        for feedback in ans.feedback_results.all()
                    )
                )
                latest_revision = ans.latest_submission_revision() if ans else None
                activity.needs_rewrite = bool(
                    latest_revision and any(
                        feedback.is_published and feedback.is_rewrite_assigned
                        for feedback in latest_revision.feedback_results.all()
                    )
                )
                activity.priority_status = (
                    'rewrite' if activity.needs_rewrite
                    else 'feedback' if activity.has_new_feedback
                    else 'new' if activity.is_new
                    else ''
                )
                
                # 디버깅 로그 추가
                print(f"[DASHBOARD] 학생 {student_profile.name} - 활동 {activity.id} 매칭 결과: {ans}", flush=True)
                
                if activity.has_submitted:
                    completed_count += 1

            priority_rank = {'rewrite': 0, 'feedback': 1, 'new': 2}
            student_course_notebooks = list(
                CourseNotebook.objects.filter(
                    target_students=student_profile,
                    is_archived=False,
                ).select_related('teacher').annotate(
                    my_page_count=Count(
                        'pages',
                        filter=Q(pages__student=student_profile),
                        distinct=True,
                    ),
                    section_count=Count('sections', distinct=True),
                    material_count=Count('materials', distinct=True),
                ).distinct()
            )
            student_attendance_folders = list(
                AttendanceReportFolder.objects.filter(
                    target_students=student_profile,
                    is_active=True,
                ).filter(
                    Q(operation_start_date__isnull=True) | Q(operation_start_date__lte=timezone.localdate()),
                    Q(operation_end_date__isnull=True) | Q(operation_end_date__gte=timezone.localdate()),
                ).select_related('teacher').order_by('-created_at').distinct()
            )
            reports_by_folder = {
                report.folder_id: report
                for report in AttendanceReport.objects.filter(
                    folder__in=student_attendance_folders,
                    student=student_profile,
                )
            }
            for folder in student_attendance_folders:
                folder.my_report = reports_by_folder.get(folder.id)
            past_report_folder_ids = set(
                AttendanceReport.objects.filter(
                    student=student_profile, submitted_at__isnull=False,
                ).values_list('folder_id', flat=True)
            )
            visible_attendance_ids = past_report_folder_ids | {
                folder.id for folder in student_attendance_folders
            }
            student_attendance_history = list(
                AttendanceReportFolder.objects.filter(
                    target_students=student_profile, id__in=visible_attendance_ids,
                ).order_by('-created_at').distinct()
            )
            attendance_completed_count = sum(
                1 for folder in student_attendance_folders
                if folder.my_report and folder.my_report.submitted_at
            )
            
            # 3. [개편] 표준 카테고리 기준 블록 생성
            category_blocks = []
            
            # 모델에 정의된 7대 카테고리 표준 리스트를 순회합니다.
            for cat_code, cat_name in Activity.CATEGORY_CHOICES:
                # 이미 매칭이 완료된 activities_list에서 필터링하여 속성을 유지함
                items = [a for a in activities_list if cat_code.strip().lower() in a.category.strip().lower()]
                course_notebooks = (
                    student_course_notebooks if cat_code == 'SUBJECT_ACTIVITY' else []
                )
                attendance_folders = (
                    student_attendance_history if cat_code == 'SCHOOL_LIFE' else []
                )
                
                if items or course_notebooks or attendance_folders:
                    priority_items = sorted(
                        (activity for activity in items if activity.priority_status),
                        key=lambda activity: priority_rank[activity.priority_status],
                    )
                    category_blocks.append({
                        'name': cat_name,
                        'items': items,
                        'priority_items': priority_items,
                        'course_notebooks': course_notebooks,
                        'attendance_folders': attendance_folders,
                    })

            context.update({
                'student': student_profile,
                'student_course_notebooks': student_course_notebooks,
                'student_attendance_folders': student_attendance_folders,
                'category_blocks': category_blocks,
                'activities': activities_list,
                'completed_count': completed_count + attendance_completed_count,
                'ongoing_count': (
                    len(activities_list) - completed_count
                    + len(student_attendance_folders) - attendance_completed_count
                ),
                'now': now
            })

        # 학생 전용 템플릿 반환
        return render(request, 'activities/student_dashboard.html', context)
    
    # 2. 교사/대표 공통 로직 시작 (TEACHER와 LEADER 모두 진입)
    if user.role in ['LEADER', 'TEACHER', 'ADMIN']:
        print(f"--- [DEBUG] 교사 대시보드 진입: {user.name} (Role: {user.role}) ---", flush=True)

        # [2-1] 학교 대표(LEADER) 전용 데이터 처리 (기존 기능 100% 유지)
        if user.role in ['LEADER', 'ADMIN'] and user.school:
            guest_teachers = CustomUser.objects.filter(
                school=user.school,
                approval_status=CustomUser.ApprovalStatus.PENDING,
            )
            school_students = Student.objects.filter(school=user.school)
            context['guest_teachers'] = guest_teachers
            context['pending_teachers'] = guest_teachers
            context['school_students'] = school_students
            context['student_count'] = school_students.count()

        # [2-2] 모든 활동 가져오기
        my_activities = Activity.objects.filter(teacher=user).order_by('-created_at')
        Activity.sync_scheduled_states(my_activities)
        now = timezone.now()
        completed_count = my_activities.filter(
            Q(deadline__lt=now) | Q(is_active=False)
        ).distinct().count()
        print(f"--- [DEBUG] 총 생성 활동 수: {my_activities.count()}건 ---", flush=True)

        # [2-3] 7대 카테고리 블록 생성 로직 (버그 수정 및 기능 통합)
        category_blocks = []
        
        # 모델에 정의된 7대 대분류 표준 리스트를 순회합니다.
        for cat_code, cat_name in Activity.CATEGORY_CHOICES:
            # 해당 카테고리에 속하는 활동들 필터링 (공백 제거 및 포함 검사)
            # .strip()을 통해 'CREATIVE ' 처럼 공백이 섞인 데이터도 정확히 잡아냅니다.
            items = my_activities.filter(category__icontains=cat_code.strip())
            
            if items.exists():
                print(f"--- [DEBUG] 카테고리 매칭 성공: {cat_name} ({items.count()}건) ---", flush=True)
                
                # 각 활동 아이템에 필요한 부가 정보(설정, 제출현황) 세팅
                for item in items:
                    # 기존 기능: 동적 폼 라벨 설정 심기
                    item.form_config = get_form_config(item.sub_category)
                    
                # 블록에 추가    
                category_blocks.append({
                    'name': cat_name,
                    'items': items,
                    'count': items.count()
                })

        # 템플릿으로 데이터 전달
        context['category_blocks'] = category_blocks
        context['total_activity_count'] = my_activities.count()
        context['completed_count'] = completed_count
        context['now'] = now  # [추가] 500 에러 방지를 위한 현재 시간 전달

        print(f"--- [DEBUG] 최종 생성된 대시보드 블록 수: {len(category_blocks)}개 ---", flush=True)
        return render(request, 'dashboard.html', context)

    # 3. 그 외 권한 (관리자 등) 처리
    context['now'] = timezone.now()  # [추가] 500 에러 방지
    return render(request, 'dashboard.html', context)

# 1. 회원가입 뷰
class SignUpView(generic.CreateView):
    form_class = CustomUserCreationForm
    success_url = reverse_lazy('dashboard')  # 가입 성공 시 이동할 곳
    template_name = 'registration/signup.html'

    def form_valid(self, form):
        user = form.save(commit=False)
        representative_exists = CustomUser.objects.filter(
            school=user.school,
            is_representative=True,
            is_approved=True,
        ).exists()

        if representative_exists:
            user.role = CustomUser.Role.GUEST
            user.is_representative = False
            user.is_approved = False
            user.approval_status = CustomUser.ApprovalStatus.PENDING
            signup_message = "게스트 교사로 가입되었습니다. 대표 교사에게 승인을 요청하세요."
        else:
            user.role = CustomUser.Role.LEADER
            user.is_representative = True
            user.is_approved = True
            user.approval_status = CustomUser.ApprovalStatus.APPROVED
            signup_message = "해당 학교의 첫 교사로 가입되어 대표 교사 권한이 부여되었습니다."

        user.save()
        form.save_m2m()
        self.object = user
        
        # 로그인처리
        login(self.request, user, backend='accounts.backends.EmailOrUsernameBackend')
        messages.info(self.request, signup_message)
        return redirect(self.get_success_url())

# 학생 개별 등록 페이지
@login_required
@teacher_required
def student_create(request):
    if not can_manage_students(request.user):
        messages.error(request, "학생 관리 권한이 없습니다.")
        return redirect('student_list')

    if request.method == 'POST':
        form = StudentForm(request.POST)
        # (학교 코드 받는 로직 삭제함)

        if form.is_valid():
            student = form.save(commit=False)
            student.teacher = request.user
            student.school = request.user.school
            
            # 입력받은 이메일을 아이디로 사용
            student_email = form.cleaned_data['email']
            
            # 비밀번호 규칙
            student_code = f"{student.grade}{student.class_no:02d}{student.number:02d}"
            password_raw = f"s{student_code}!@"
            
            # 계정 생성
            user, created = CustomUser.objects.get_or_create(
                username=student_email, # ★ 아이디 = 이메일
                defaults={
                    'name': student.name,
                    'email': student_email,
                    'password': make_password(password_raw),
                    'school': request.user.school,
                    'role': 'STUDENT',
                    'is_active': True
                }
            )
            
            student.save()
            messages.success(request, f"{student.name} 학생 등록 완료")
            return redirect('student_list')
    else:
        form = StudentForm()
    
    return render(request, 'accounts/student_form.html', {'form': form})

# 2. 정보수정
@login_required
def profile_settings(request):
    user = request.user
    # 학생이면 무조건 보안(비밀번호) 탭으로 고정, 교사는 URL 파라미터 따름
    if user.role == 'STUDENT':
        active_tab = 'security'
    else:
        active_tab = request.GET.get('tab', 'profile')
    
    if request.method == 'POST':
        if 'request_approval' in request.POST and user.role != 'STUDENT':
            user.is_approved = False
            user.approval_status = CustomUser.ApprovalStatus.PENDING
            user.role = CustomUser.Role.GUEST
            user.save(update_fields=['is_approved', 'approval_status', 'role'])
            messages.success(request, "승인 재요청이 접수되었습니다. 대표 교사의 승인을 기다려 주세요.")
            return redirect('/accounts/profile-settings/?tab=profile')

        # 1. 정보 수정 (교사 전용)
        if 'update_profile' in request.POST and user.role != 'STUDENT':
            profile_form = UserUpdateForm(request.POST, instance=user)
            if profile_form.is_valid():
                updated_user = profile_form.save(commit=False)
                if user.approval_status == CustomUser.ApprovalStatus.DENIED:
                    updated_user.is_approved = False
                    updated_user.approval_status = CustomUser.ApprovalStatus.PENDING
                    updated_user.role = CustomUser.Role.GUEST
                    messages.success(request, "정보가 수정되었고 승인 재요청이 접수되었습니다.")
                else:
                    messages.success(request, "정보가 수정되었습니다.")
                updated_user.save()
                return redirect('/accounts/profile-settings/?tab=profile')

        # 2. 비밀번호 변경 (공통)
        elif 'change_password' in request.POST:
            password_form = PasswordChangeForm(user, request.POST)
            if password_form.is_valid():
                user = password_form.save()
                update_session_auth_hash(request, user) # 세션 유지
                messages.success(request, "비밀번호가 변경되었습니다.")
                # 이동 후에도 탭 유지
                return redirect(f'/accounts/profile-settings/?tab=security')
            else:
                active_tab = 'security'
    
    # GET 요청 시 폼 초기화
    profile_form = UserUpdateForm(instance=user) if user.role != 'STUDENT' else None
    password_form = PasswordChangeForm(user)

    return render(request, 'accounts/profile_settings.html', {
        'profile_form': profile_form,
        'password_form': password_form,
        'active_tab': active_tab,
        'can_request_approval': user.approval_status == CustomUser.ApprovalStatus.DENIED,
    })


@login_required
def admin_teacher_list(request):
    if not can_manage_teachers(request.user):
        messages.error(request, "교사 관리 권한이 없습니다.")
        return redirect('dashboard')

    is_admin = request.user.role == CustomUser.Role.ADMIN
    q = request.GET.get('q', '').strip()
    school_id = request.GET.get('school', '').strip()
    sort = request.GET.get('sort', '-date_joined')
    per_page = request.GET.get('per_page', '10')
    if per_page not in ('10', '20', '30'):
        per_page = '10'

    teachers = CustomUser.objects.exclude(
        role=CustomUser.Role.STUDENT
    ).select_related('school', 'subject')

    if not is_admin:
        teachers = teachers.filter(school=request.user.school)
        school_id = str(request.user.school_id)

    if q:
        teachers = teachers.filter(
            Q(name__icontains=q)
            | Q(email__icontains=q)
            | Q(username__icontains=q)
            | Q(school__name__icontains=q)
        )

    if is_admin and school_id and school_id.isdigit():
        teachers = teachers.filter(school_id=school_id)
    elif is_admin and school_id:
        school_id = ''

    sort_map = {
        'school': ('school__name', 'name', '-date_joined'),
        'name': ('name', 'email'),
        'date_joined': ('date_joined', 'name'),
        '-date_joined': ('-date_joined', 'name'),
    }
    teachers = teachers.order_by(*sort_map.get(sort, sort_map['-date_joined']))

    paginator = Paginator(teachers, int(per_page))
    page_obj = paginator.get_page(request.GET.get('page', 1))
    query_params = request.GET.copy()
    query_params.pop('page', None)
    query_string = query_params.urlencode()

    if is_admin:
        school_ids = CustomUser.objects.exclude(
            role=CustomUser.Role.STUDENT
        ).exclude(
            school__isnull=True
        ).values_list('school_id', flat=True).distinct()
        schools = School.objects.filter(id__in=school_ids).order_by('name')
    else:
        schools = School.objects.filter(id=request.user.school_id)

    teacher_pool = CustomUser.objects.exclude(role=CustomUser.Role.STUDENT)
    if not is_admin:
        teacher_pool = teacher_pool.filter(school=request.user.school)
    summary = {
        'total': teacher_pool.count(),
        'approved': teacher_pool.filter(approval_status=CustomUser.ApprovalStatus.APPROVED).count(),
        'pending': teacher_pool.filter(approval_status=CustomUser.ApprovalStatus.PENDING).count(),
        'denied': teacher_pool.filter(approval_status=CustomUser.ApprovalStatus.DENIED).count(),
        'representative': teacher_pool.filter(is_representative=True).count(),
    }

    return render(request, 'accounts/admin_teacher_list.html', {
        'page_obj': page_obj,
        'teachers': page_obj.object_list,
        'schools': schools,
        'summary': summary,
        'q': q,
        'selected_school': school_id,
        'sort': sort,
        'per_page': per_page,
        'query_string': query_string,
        'is_admin_teacher_manager': is_admin,
    })


@login_required
@require_POST
def admin_teacher_update(request, user_id):
    if not can_manage_teachers(request.user):
        return JsonResponse({'status': 'error', 'message': '교사 관리 권한이 없습니다.'}, status=403)

    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': '요청 데이터 형식이 올바르지 않습니다.'}, status=400)

    action = payload.get('action')

    with transaction.atomic():
        target_user = get_object_or_404(
            CustomUser.objects.select_for_update().select_related('school'),
            id=user_id,
        )

        if target_user.role == CustomUser.Role.STUDENT:
            return JsonResponse({'status': 'error', 'message': '학생 계정은 이 화면에서 관리할 수 없습니다.'}, status=400)

        if target_user.id == request.user.id:
            return JsonResponse({'status': 'error', 'message': '현재 로그인한 본인 계정은 이 화면에서 변경할 수 없습니다.'}, status=400)

        if request.user.role != CustomUser.Role.ADMIN and target_user.school_id != request.user.school_id:
            return JsonResponse({'status': 'error', 'message': '소속 학교 교사만 관리할 수 있습니다.'}, status=403)

        before = {
            'role': target_user.role,
            'is_approved': target_user.is_approved,
            'approval_status': target_user.approval_status,
            'is_representative': target_user.is_representative,
        }

        if action == 'approve':
            target_user.is_approved = True
            target_user.approval_status = CustomUser.ApprovalStatus.APPROVED
            target_user.role = CustomUser.Role.LEADER if target_user.is_representative else CustomUser.Role.TEACHER
        elif action == 'deny':
            target_user.is_approved = False
            target_user.approval_status = CustomUser.ApprovalStatus.DENIED
            target_user.is_representative = False
            target_user.role = CustomUser.Role.GUEST
        elif action == 'toggle_representative':
            make_representative = payload.get('is_representative')
            if make_representative is None:
                make_representative = not target_user.is_representative
            make_representative = bool(make_representative)

            target_user.is_representative = make_representative
            if make_representative:
                target_user.is_approved = True
                target_user.approval_status = CustomUser.ApprovalStatus.APPROVED
                target_user.role = CustomUser.Role.LEADER
            elif target_user.role == CustomUser.Role.LEADER:
                target_user.role = CustomUser.Role.TEACHER if target_user.is_approved else CustomUser.Role.GUEST
        else:
            return JsonResponse({'status': 'error', 'message': '지원하지 않는 작업입니다.'}, status=400)

        target_user.save(update_fields=['role', 'is_approved', 'approval_status', 'is_representative'])

    logger.info(
        "ADMIN_TEACHER_UPDATE admin=%s target=%s action=%s before=%s after=%s",
        request.user.id,
        target_user.id,
        action,
        before,
        {
            'role': target_user.role,
            'is_approved': target_user.is_approved,
            'approval_status': target_user.approval_status,
            'is_representative': target_user.is_representative,
        },
    )

    return JsonResponse({
        'status': 'success',
        'message': f'{target_user.name} 선생님의 권한이 변경되었습니다.',
        'teacher': {
            'id': target_user.id,
            'role': target_user.role,
            'role_label': target_user.get_role_display(),
            'approval_status': target_user.approval_status,
            'approval_label': target_user.get_approval_status_display(),
            'is_approved': target_user.is_approved,
            'is_representative': target_user.is_representative,
        },
    })

@login_required
@teacher_required
def student_list(request):
    # 1. 내 학생들 전체 가져오기 (기본)
    all_students = get_accessible_students(request.user)

    # 2. 필터용 계층 데이터 만들기 (학년 -> 반)
    # (activity_result와 동일한 안전한 로직 사용)
    temp_data = {}
    for s in all_students:
        g = s.grade
        c = s.class_no
        if g not in temp_data: temp_data[g] = []
        if c not in temp_data[g]: temp_data[g].append(c)
    
    filter_data = []
    for g in sorted(temp_data.keys()):
        filter_data.append({
            'grade': g,
            'classes': sorted(list(set(temp_data[g])))
        })

    # 3. 검색 조건 가져오기
    selected_targets = request.GET.getlist('target') 
    selected_student_ids = request.GET.getlist('student_id')
    name_query = request.GET.get('q', '')

    # 4. 초기 진입 시 기본값 설정 (1학년 1반)
    # (검색어도 없고, 선택도 안 했을 때 데이터가 너무 많으면 느리므로 첫 반만 보여줌)
    if not selected_targets and not selected_student_ids and not name_query:
        if filter_data:
            g = filter_data[0]['grade']
            c = filter_data[0]['classes'][0]
            selected_targets = [f"{g}_{c}"]

    # 5. 필터링 적용
    students = all_students

    if selected_targets:
        q_objects = Q()
        for t in selected_targets:
            if '_' in t:
                g, c = t.split('_')
                q_objects |= Q(grade=g, class_no=c)
        students = students.filter(q_objects)

    if selected_student_ids:
        students = students.filter(id__in=selected_student_ids)

    if name_query:
        students = students.filter(name__contains=name_query)

    # 6. 현재 활성화된(화면에 보이는) 학생 IDs (모달 체크박스 상태 동기화용)
    current_targets = list(map(str, students.values_list('id', flat=True)))

    context = {
        'students': students,
        'filter_data': filter_data,       # ★ 트리 데이터 전달
        'student_tree': get_student_tree(request.user), # ★ 글로벌 모달 트리 데이터 전달
        'selected_targets': selected_targets, # ★ 선택 상태 유지
        'selected_student_ids': selected_student_ids,
        'current_targets': current_targets,
        'current_q': name_query,
        'can_manage_students': can_manage_students(request.user),
    }
    
    return render(request, 'accounts/student_list.html', context)

# 3. 엑셀 일괄 등록 뷰
@login_required
@teacher_required
def student_upload(request):
    if not can_manage_students(request.user):
        messages.error(request, "학생 관리 권한이 없습니다.")
        return redirect('student_list')

    if request.method == 'POST' and request.FILES.get('excel_file'):
        excel_file = request.FILES['excel_file']
        try:
            df = pd.read_excel(excel_file)
            
            # 교사의 학교 정보 확인
            if not request.user.school:
                messages.error(request, "선생님의 소속 학교 정보가 없습니다. 관리자에게 문의하세요.")
                return redirect('student_list')

            count = 0
            
            # 트랜잭션으로 속도 향상 및 안전성 확보
            with transaction.atomic():
                for index, row in df.iterrows():
                    # 1. 엑셀 데이터 추출
                    grade = int(row['학년'])
                    class_no = int(row['반'])
                    number = int(row['번호'])
                    name = str(row['이름'])
                    
                    # ★ [핵심] 엑셀의 '이메일(ID)' 컬럼 읽기 (공백 제거)
                    # (엑셀 파일 헤더가 반드시 '이메일(ID)' 여야 합니다)
                    email = str(row['이메일(ID)']).strip()

                    # 이메일이 없거나 비어있으면 건너뜀
                    if not email or email == 'nan':
                        continue

                    # 2. 비밀번호 생성 규칙: s + 학번 + !@ (예: s10101!@)
                    student_code = f"{grade}{class_no:02d}{number:02d}"
                    password_raw = f"s{student_code}!@"

                    # 3. 학생 계정(User) 생성
                    # ★ 아이디(username)를 이메일로 설정
                    user, created = CustomUser.objects.get_or_create(
                        username=email, 
                        defaults={
                            'name': name,
                            'email': email,
                            'password': make_password(password_raw),
                            'school': request.user.school,
                            'role': 'STUDENT',
                            'is_active': True
                        }
                    )
                    
                    # 4. 학생 명부(Student) 저장
                    # ★ Student 테이블에도 email을 저장해야 명렬표에 나옵니다.
                    Student.objects.update_or_create(
                        school=request.user.school,
                        grade=grade, 
                        class_no=class_no, 
                        number=number,
                        defaults={
                            'name': name,
                            'email': email,
                            'teacher': request.user,
                        }
                    )
                    count += 1
            
            messages.success(request, f"{count}명의 학생이 성공적으로 등록되었습니다!")

        except KeyError as e:
             messages.error(request, f"엑셀 파일 양식이 틀렸습니다. '{str(e)}' 컬럼이 있는지 확인해주세요.")
        except Exception as e:
            messages.error(request, f"오류 발생: {str(e)}")
    
    return redirect('student_list')

# 학교 검색 API (AJAX 요청 처리)
def search_school(request):
    query = request.GET.get('q', '') # 검색어 가져오기
    if query:
        # 이름에 검색어가 포함된 학교 찾기 (최대 30개만)
        schools = School.objects.filter(name__contains=query)[:30]
        results = [{'id': s.id, 'name': s.name, 'office': s.office} for s in schools]
    else:
        results = []
    return JsonResponse({'results': results})



# 이메일 중복 체크 API
def check_email_duplicate(request):
    email = request.GET.get('email', None)
    data = {
        'is_taken': CustomUser.objects.filter(email=email).exists()
    }
    if data['is_taken']:
        data['error_message'] = '이미 사용 중인 이메일입니다.'
    return JsonResponse(data)

# 1단계: 파일 업로드
@login_required
@teacher_required
def ai_generator_step1(request):
    if request.method == 'POST' and request.FILES.get('excel_file'):
        excel_file = request.FILES['excel_file']
        try:
            # 엑셀 읽기
            df = pd.read_excel(excel_file)
            
            # 세션에 데이터 및 파일명 저장
            request.session['df_data'] = df.to_json()
            request.session['df_columns'] = df.columns.tolist()
            request.session['uploaded_filename'] = excel_file.name # ★ 파일명 저장
            
            return redirect('ai_generator_step2')
        except Exception as e:
            messages.error(request, f"파일 읽기 실패: {str(e)}")
            
    return render(request, 'accounts/ai_generator_step1.html')

# 2단계: 설정 및 실행
@login_required
@teacher_required
def ai_generator_step2(request):
    df_json = request.session.get('df_data')
    columns = request.session.get('df_columns')
    filename = request.session.get('uploaded_filename', '파일 없음') # ★ 파일명 가져오기

    if not df_json:
        messages.error(request, "파일 정보가 만료되었습니다. 다시 업로드해주세요.")
        return redirect('ai_generator_step1')
    
    # 2. [필수] 전체 데이터 개수 세기 (진행률 바 표시용)
    try:
        df = pd.read_json(df_json)
        total_rows = len(df) # ★ 전체 학생 수
    except:
        total_rows = 0
    
    # 카테고리 및 템플릿 데이터 구조화 (JSON 변환용) ---
    # 구조: { 대분류ID: { name: "대분류명", children: { 소분류ID: { name: "소분류명", templates: [템플릿들...] } } } }
    
    tree_data = {}
    # 부모가 없는 최상위 카테고리 가져오기 (대분류)
    main_categories = PromptCategory.objects.filter(parent__isnull=True)

    for main in main_categories:
        # 대분류의 자식들 (소분류)
        sub_cats = PromptCategory.objects.filter(parent=main)
        
        children_data = {}
        has_content = False # 내용물이 있는지 체크
        
        for sub in sub_cats:
            # 소분류에 연결된 템플릿들
            templates = PromptTemplate.objects.filter(category=sub)
            
            # 템플릿이 하나라도 있으면 목록 생성
            if templates.exists():
                has_content = True
                temp_list = []
                for t in templates:
                    # 분량 옵션 값 처리
                    len_val = ""
                    if t.length_option:
                        len_val = t.length_option.value
                    
                    temp_list.append({
                        'id': t.id,
                        'title': t.title,
                        'description': t.description,   # 사용 가이드
                        'context': t.context,
                        'task': t.task,
                        'example': t.output_example,
                        'length': len_val   # 분량 옵션 값
                    })
                
                children_data[sub.id] = {
                    'name': sub.name,
                    'templates': temp_list
                }
        
        # 소분류가 하나라도 있거나, 템플릿이 있는 경우에만 트리에 추가
        if children_data: 
            tree_data[main.id] = {
                'name': main.name,
                'children': children_data
            }

    # 분량 옵션 리스트
    length_options = PromptLengthOption.objects.all()
    
    # [공통 데이터 묶음] - 화면에 보낼 재료들
    context = {
        'columns': columns,
        'filename': filename,
        'tree_data_json': json.dumps(tree_data), # JSON으로 변환해서 전달
        'length_options': length_options,
        'total_rows': total_rows,  # ★ [필수 추가] 전체 행 개수
    }

    # POST 요청(분석 실행)은 이제 JavaScript(API)가 하므로, 
    # 여기서는 무조건 화면(HTML)만 보여주면 됩니다.
    return render(request, 'accounts/ai_generator_step2.html', context)

def call_openai_api(api_key, model, prompt_system, prompt_user, temperature=0.7):
    """
    OpenAI API를 직접 호출하는 헬퍼 함수
    """
    url = "https://api.openai.com/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": FORCED_AI_ANALYSIS_MODEL,
        "messages": [
            {"role": "system", "content": prompt_system},
            {"role": "user", "content": prompt_user}
        ],
        "temperature": temperature
    }
    
    # 가비아 환경의 특성을 고려해 timeout 60초 설정
    response = requests.post(url, headers=headers, json=payload, timeout=60)
    
    if response.status_code == 200:
        return response.json()['choices'][0]['message']['content']
    else:
        # 에러 발생 시 로그를 남김
        error_msg = response.json().get('error', {}).get('message', '알 수 없는 에러')
        print(f"DEBUG: OpenAI API Error ({response.status_code}): {error_msg}")
        raise Exception(f"AI 응답 실패: {error_msg}")
    
# 1명씩 처리하는 API (JavaScript가 호출함)
@csrf_exempt
@login_required
def api_process_one_row(request):
    if request.method == 'POST':
        try:
            body = json.loads(request.body)
            row_index = body.get('index')
            selected_cols = body.get('selected_cols')
            prompt_system = body.get('prompt_system')
            temperature = float(body.get('temperature', 0.7))
            # 분석 모델은 프론트엔드 전달값을 무시하고 서버에서 고정합니다.
            ai_model = FORCED_AI_ANALYSIS_MODEL
            
            # 세션에서 데이터 원본 가져오기
            df_json = request.session.get('df_data')
            df = pd.read_json(df_json)
            
            # 해당 행(Row) 데이터 가져오기
            row = df.iloc[row_index]
            
            # 실행여부 체크
            if '실행여부' in df.columns:
                val = str(row['실행여부']).strip().lower()
                if val not in ['1', '1.0', 'true']:
                    return JsonResponse({'status': 'skip', 'result': ''})

            # 프롬프트 재료 조합
            context_parts = []
            for col in selected_cols:
                if col in row:
                    val = str(row[col])
                    if '이름' in col or 'name' in col.lower():
                        context_parts.append(f"[학생이름: {val}]")
                    else:
                        context_parts.append(f"{col}: {val}")
            
            context_text = " / ".join(context_parts)
            
            final_prompt = f"[기초자료]\n{context_text}\n\n[지시사항]\n{prompt_system}"
            result_text = ""

            # ---------------------------------------------------------
            # [분기 1] OpenAI GPT 사용
            # ---------------------------------------------------------
            if ai_model.startswith('gpt'):
                # 1. 키 가져오기 (멀티 키 지원)
                config = SystemConfig.objects.get(key_name='OPENAI_API_KEY')
                api_keys_list = [k.strip() for k in config.value.split(',') if k.strip()]
                
                if not api_keys_list:
                    return JsonResponse({'status': 'error', 'message': 'OpenAI API 키가 없습니다.'})
            
                selected_key = random.choice(api_keys_list) # 랜덤 키 선택

                # 2. [변경 포인트] 라이브러리 대신 직접 만든 call_openai_api 함수 호출
                try:
                    result_text = call_openai_api(
                        api_key=selected_key,
                        model=ai_model,
                        prompt_system="당신은 생활기록부 전문가입니다.", # 시스템 역할
                        prompt_user=final_prompt,                      # 조합된 데이터 + 지시사항
                        temperature=temperature
                    )
                except Exception as api_err:
                    print(f"DEBUG: OpenAI API Call Failed - {str(api_err)}")
                    return JsonResponse({'status': 'error', 'message': f'API 호출 에러: {str(api_err)}'})

            # ---------------------------------------------------------
            # [분기 2] Google Gemini 사용 (신규)
            # ---------------------------------------------------------
            elif ai_model.startswith('gemini'):
                try:
                    config = SystemConfig.objects.get(key_name='GOOGLE_API_KEY')
                    api_key = config.value
                    
                    # Gemini API 주소 (REST API)
                    url = f"https://generativelanguage.googleapis.com/v1beta/models/{ai_model}:generateContent?key={api_key}"
                    
                     # 보낼 데이터 포장
                    payload = {
                        "contents": [{
                            "parts": [{"text": f"당신은 생활기록부 전문가입니다.\n{final_prompt}"}]
                        }],
                        "generationConfig": {
                            "temperature": temperature
                        }
                    }
                    
                    # 직접 전송 (requests 사용)
                    response = requests.post(url, json=payload)
                    response_data = response.json()
                    
                    # 결과 추출
                    if "candidates" in response_data:
                        result_text = response_data["candidates"][0]["content"]["parts"][0]["text"]
                    else:
                        # 에러 발생 시 구글이 보낸 메시지 확인
                        result_text = f"[Google 오류] {response_data}"
                        
                except Exception as e:
                    return JsonResponse({'status': 'error', 'message': f'통신 오류: {str(e)}'})

            return JsonResponse({'status': 'success', 'result': result_text})
            
        except Exception as e:
            return JsonResponse({'status': 'error', 'message': str(e)})
            
    return JsonResponse({'status': 'fail'}, status=400)


# 최종 결과 엑셀 다운로드 API
@csrf_exempt
@login_required
def api_download_excel(request):
    if request.method == 'POST':
        try:
            ## 1. 전달된 결과 데이터 확인
            results_json = request.POST.get('results')
            target_col = request.POST.get('target_col_name', 'AI_결과')
            
            if not results_json:
                return HttpResponse("결과 데이터가 없습니다.", status=400)

            results = json.loads(results_json)
            
            # 2. 세션에서 원본 데이터 복구
            df_json = request.session.get('df_data')
            if not df_json:
                return HttpResponse("세션이 만료되었습니다. 다시 시도해주세요.", status=400)
            
            df = pd.read_json(df_json)
            
            # 3. 데이터 개수 맞춤 확인 (매우 중요)
            # 만약 결과 개수와 엑셀 행 수가 다르면 에러가 날 수 있으므로 보정
            if len(results) < len(df):
                results.extend([''] * (len(df) - len(results)))
            elif len(results) > len(df):
                results = results[:len(df)]

            # 4. 결과 열 추가
            df[target_col] = results
            
            # 5. 엑셀 파일 생성 (안전한 방식)
            output = io.BytesIO()
            with pd.ExcelWriter(output, engine='openpyxl') as writer:
                df.to_excel(writer, index=False)
            output.seek(0)
            
            uploaded_filename = request.session.get('uploaded_filename', 'result.xlsx')
            download_filename = f"Result_{uploaded_filename}"
            
            response = HttpResponse(
                output.getvalue(),
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            )
            
            from urllib.parse import quote
            response['Content-Disposition'] = f'attachment; filename*=UTF-8\'\'{quote(download_filename)}'
            return response
            
        except Exception as e:
            # 에러 발생 시 로그에 상세 내용 출력
            import traceback
            print(traceback.format_exc())
            return HttpResponse(f"엑셀 생성 중 서버 오류: {str(e)}", status=500)
        
# 게스트 교사 승인하기 (학교 대표 전용)
@login_required
def approve_teacher(request, user_id):
    # 승인 대상 교사 찾기
    target_user = get_object_or_404(CustomUser, id=user_id)
    
    # [보안 검사]
    # 1. 요청한 사람이 '학교 대표(LEADER)'인가?
    # 2. 요청한 사람과 대상 교사가 '같은 학교'인가?
    if can_manage_students(request.user) and request.user.school == target_user.school:
        target_user.role = CustomUser.Role.TEACHER
        target_user.is_approved = True
        target_user.approval_status = CustomUser.ApprovalStatus.APPROVED
        target_user.save(update_fields=['role', 'is_approved', 'approval_status'])
        messages.success(request, f"{target_user.name} 선생님을 승인했습니다.")
    else:
        messages.error(request, "권한이 없거나 다른 학교 선생님입니다.")
    
    return redirect('dashboard')


@login_required
def deny_teacher(request, user_id):
    target_user = get_object_or_404(CustomUser, id=user_id)

    if can_manage_students(request.user) and request.user.school == target_user.school:
        target_user.role = CustomUser.Role.GUEST
        target_user.is_approved = False
        target_user.approval_status = CustomUser.ApprovalStatus.DENIED
        target_user.save(update_fields=['role', 'is_approved', 'approval_status'])
        messages.success(request, f"{target_user.name} 선생님의 승인을 거절했습니다.")
    else:
        messages.error(request, "권한이 없거나 다른 학교 선생님입니다.")

    return redirect('dashboard')

# 비밀번호 초기화 로직
@login_required
@teacher_required
def reset_student_password(request, student_id):
    if not can_manage_students(request.user):
        messages.error(request, "학생 관리 권한이 없습니다.")
        return redirect('student_list')

    try:
        # 학생 찾기
        student = get_accessible_students(request.user).get(id=student_id)
        
        # User 계정 찾기 (학생 명부와 이름/학년/반이 일치하는 유저)
        # (주의: 이메일 기반이라 Student 모델과 User 모델 연결이 약할 수 있음.
        #  가장 정확한 건 Student 모델에 user 필드(OneToOne)를 두는 것이지만,
        #  지금 구조에서는 이름과 학교로 찾아야 함)
        
        target_users = CustomUser.objects.filter(
            name=student.name, 
            school=request.user.school,
            role='STUDENT'
        )
        
        # 동명이인이 있을 수 있으므로 주의 필요하지만, 일단 첫 번째 매칭
        if target_users.exists():
            user = target_users.first()
            
            # 초기화 규칙: s + 학번 + !@
            student_code = f"{student.grade}{student.class_no:02d}{student.number:02d}"
            new_pw = f"s{student_code}!@"
            
            user.set_password(new_pw)
            user.save()
            messages.success(request, f"{student.name} 학생 비밀번호 초기화 완료: {new_pw}")
        else:
            messages.error(request, "해당 학생의 계정을 찾을 수 없습니다.")

    except Exception as e:
        messages.error(request, f"오류: {str(e)}")
        
    return redirect('dashboard')

# 학생 삭제
@login_required
@teacher_required
def student_delete(request, student_id):
    if not can_manage_students(request.user):
        messages.error(request, "학생 관리 권한이 없습니다.")
        return redirect('student_list')

    try:
        # 1. 지울 학생 명부 찾기 (내 학생인지 확인)
        student = get_accessible_students(request.user).get(id=student_id)
        target_email = student.email
        student_name = student.name
        
        # 2. 명부(Student)에서 먼저 삭제
        student.delete()
        
        # 3. 로그인 계정(User) 찾아서 삭제
        # (이메일이 일치하고, 학생 권한인 계정만 삭제)
        if target_email:
            user_to_delete = CustomUser.objects.filter(
                email=target_email, 
                role='STUDENT'
            )
            if user_to_delete.exists():
                user_to_delete.delete()
                
        messages.success(request, f"{student_name} 학생의 정보와 계정을 모두 삭제했습니다.")
        
    except Student.DoesNotExist:
        messages.error(request, "학생을 찾을 수 없거나 권한이 없습니다.")
    except Exception as e:
        messages.error(request, f"삭제 중 오류 발생: {str(e)}")
        
    return redirect('student_list')

@login_required
def profile_update(request):
    if request.method == 'POST':
        form = UserUpdateForm(request.POST, instance=request.user)
        if form.is_valid():
            form.save()
            messages.success(request, "회원 정보가 수정되었습니다.")
            return redirect('dashboard')
    else:
        form = UserUpdateForm(instance=request.user)
    return render(request, 'accounts/profile_update.html', {'form': form})

# --- 학생 관리 관련 뷰 ---
# [1] 학생 등록 허브 (학생 등록과 엑셀 업로드 중 선택하는 페이지)
@login_required
@teacher_required
def student_create_hub(request):
    if not can_manage_students(request.user):
        messages.error(request, "학생 관리 권한이 없습니다.")
        return redirect('student_list')

    # 개별 등록용 폼 준비
    form = StudentForm()
    return render(request, 'accounts/student_create_hub.html', {'form': form})

# [2] 일괄 처리 통합 API (JSON 기반)
@csrf_exempt # 스크립트에서 호출하므로 추가
@login_required
@teacher_required
def student_bulk_action(request):
    if not can_manage_students(request.user):
        return JsonResponse({'status': 'error', 'message': '학생 관리 권한이 없습니다.'}, status=403)

    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            student_ids = data.get('student_ids', [])
            action = data.get('action')
            
            # 내 학생들만 필터링 (보안)
            target_students = get_accessible_students(request.user).filter(id__in=student_ids)
            count = target_students.count()

            if action == 'delete':
                # 연동된 계정(CustomUser)도 함께 삭제
                emails = target_students.values_list('email', flat=True)
                CustomUser.objects.filter(email__in=emails, role='STUDENT').delete()
                target_students.delete()
                msg = f"{count}명의 학생과 계정을 영구 삭제했습니다."

            elif action == 'reset':
                for s in target_students:
                    # 초기화 규칙: s + 학번 + !@
                    student_code = f"{s.grade}{s.class_no:02d}{s.number:02d}"
                    new_pw = f"s{student_code}!@"
                    # 연결된 User 모델의 비밀번호 변경
                    user = CustomUser.objects.filter(email=s.email, role='STUDENT').first()
                    if user:
                        user.set_password(new_pw)
                        user.save()
                msg = f"{count}명의 비밀번호를 초기화했습니다."

            elif action == 'promote':
                new_grade = data.get('new_grade')
                new_class = data.get('new_class')
                target_students.update(grade=new_grade, class_no=new_class)
                msg = f"{count}명의 학년/반 정보를 변경했습니다."

            return JsonResponse({'status': 'success', 'message': msg})
        except Exception as e:
            return JsonResponse({'status': 'error', 'message': str(e)})

    return JsonResponse({'status': 'fail'}, status=400)

# [3] 학생 명단 엑셀 내보내기 뷰
@login_required
@teacher_required
def student_export_excel(request):
    students = get_accessible_students(request.user)
    
    wb = Workbook()
    ws = wb.active
    ws.title = "Ingrid_Student_List"
    
    # 헤더 정의
    ws.append(['학년', '반', '번호', '이름', '이메일(ID)', '최근접속일'])
    
    for s in students:
        # 연결된 유저의 최근 로그인 시간 가져오기
        user = CustomUser.objects.filter(email=s.email, role='STUDENT').first()
        last_login = timezone.localtime(user.last_login).strftime('%Y-%m-%d %H:%M') if user and user.last_login else "미접속"
        ws.append([s.grade, s.class_no, s.number, s.name, s.email, last_login])
    
    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    now = timezone.localtime(timezone.now())
    file_name = f"Student_List_{now.strftime('%Y%m%d')}.xlsx"
    response['Content-Disposition'] = f'attachment; filename={file_name}'
    wb.save(response)
    return response
# --- 학생 관리 관련 뷰 끝 ---

PERSONA_TONES = ["친절한", "신뢰있는", "친구같은", "격려하는", "간결한", "전문적인"]


def _is_system_admin(user):
    return getattr(user, 'role', None) == CustomUser.Role.ADMIN


def _deny_non_admin(request):
    if _is_system_admin(request.user):
        return None
    messages.error(request, "접근 권한이 없습니다.")
    return redirect('dashboard')


def _persona_form_values(request):
    valid_contexts = {value for value, _label in Persona.CategoryContext.choices}
    valid_task_types = {value for value, _label in Persona.TaskType.choices}
    category_context = request.POST.get('category_context', '').strip()
    task_type = request.POST.get('task_type', '').strip()
    return {
        'name': request.POST.get('name', '').strip(),
        'description': request.POST.get('description', '').strip(),
        'system_prompt': request.POST.get('system_prompt', '').strip(),
        'tone_default': request.POST.get('tone_default', '친절한').strip() or '친절한',
        'category_context': category_context if category_context in valid_contexts else '',
        'task_type': task_type if task_type in valid_task_types else '',
    }


def _system_settings_context(active_tab='basic', proctor_filter='', **extra):
    model_cfg, _ = SystemConfig.objects.get_or_create(key_name='SELECTED_AI_MODEL')
    google_key_cfg, _ = SystemConfig.objects.get_or_create(key_name='GOOGLE_API_KEY')
    google_vision_key_cfg, _ = SystemConfig.objects.get_or_create(key_name='GOOGLE_VISION_API_KEY')
    openai_key_cfg, _ = SystemConfig.objects.get_or_create(key_name='OPENAI_API_KEY')
    personas = Persona.objects.select_related('creator').all()
    cleanup_status = get_cleanup_status()
    cleanup_completed_at = None
    if cleanup_status['completed_at']:
        try:
            parsed_completed_at = parse_datetime(cleanup_status['completed_at'])
            cleanup_completed_at = timezone.localtime(parsed_completed_at) if parsed_completed_at else None
        except (TypeError, ValueError):
            cleanup_completed_at = None
    storage_status = get_proctor_storage_report()

    def format_bytes(value):
        if value is None:
            return '-'
        size = float(value)
        for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
            if size < 1024 or unit == 'TB':
                return f'{size:.1f} {unit}'
            size /= 1024

    storage_status.update({
        'used_display': format_bytes(storage_status.get('used_bytes')),
        'quota_display': format_bytes(storage_status.get('quota_bytes')),
        'available_display': format_bytes(storage_status.get('available_bytes')),
        'snapshot_display': format_bytes(storage_status.get('snapshot_bytes')),
    })
    now = timezone.now()
    local_now = timezone.localtime(now)
    today_start = timezone.make_aware(
        datetime.combine(local_now.date(), time.min),
        timezone.get_current_timezone(),
    )
    today_sessions = ProctorSession.objects.filter(updated_at__gte=today_start)
    live_cutoff = now - timedelta(seconds=30)
    proctor_operations = {
        'live': today_sessions.filter(
            status=ProctorSession.Status.RECORDING,
            last_seen_at__gte=live_cutoff,
        ).count(),
        'away': today_sessions.filter(
            Q(status__in=[
                ProctorSession.Status.AWAY,
                ProctorSession.Status.DISCONNECTED,
                ProctorSession.Status.ERROR,
            ])
            | Q(status=ProctorSession.Status.RECORDING, last_seen_at__lt=live_cutoff)
        ).count(),
        'ended': today_sessions.filter(status=ProctorSession.Status.ENDED).count(),
        'snapshots': ProctorSnapshot.objects.filter(created_at__gte=today_start).count(),
        'latest_received_at': ProctorSnapshot.objects.order_by('-created_at')
        .values_list('created_at', flat=True).first(),
    }
    proctor_filter = proctor_filter if proctor_filter in {'live', 'attention', 'ended'} else ''
    filtered_sessions = today_sessions.none()
    if proctor_filter == 'live':
        filtered_sessions = today_sessions.filter(
            status=ProctorSession.Status.RECORDING,
            last_seen_at__gte=live_cutoff,
        )
    elif proctor_filter == 'attention':
        filtered_sessions = today_sessions.filter(
            Q(status__in=[
                ProctorSession.Status.AWAY,
                ProctorSession.Status.DISCONNECTED,
                ProctorSession.Status.ERROR,
            ])
            | Q(status=ProctorSession.Status.RECORDING, last_seen_at__lt=live_cutoff)
        )
    elif proctor_filter == 'ended':
        filtered_sessions = today_sessions.filter(status=ProctorSession.Status.ENDED)

    context = {
        'active_tab': active_tab,
        'current_model': model_cfg.value,
        'google_api_key': google_key_cfg.value,
        'google_vision_api_key': google_vision_key_cfg.value,
        'openai_api_key': openai_key_cfg.value,
        'system_personas': personas.filter(creator__isnull=True),
        'personal_personas': personas.filter(creator__isnull=False),
        'tone_options': PERSONA_TONES,
        'category_options': Persona.CategoryContext.choices,
        'task_type_options': Persona.TaskType.choices,
        'cleanup_status': cleanup_status,
        'cleanup_completed_at': cleanup_completed_at,
        'proctor_storage': storage_status,
        'proctor_operations': proctor_operations,
        'proctor_filter': proctor_filter,
        'proctor_session_rows': filtered_sessions.select_related(
            'activity', 'activity__teacher', 'student'
        ).order_by('-updated_at')[:50],
    }
    context.update(extra)
    return context


# 시스템 설정 페이지 (관리자 전용)
@login_required
def admin_system_settings(request):
    denied = _deny_non_admin(request)
    if denied:
        return denied

    active_tab = request.GET.get('tab', 'basic')
    if active_tab not in {'basic', 'ai', 'personas'}:
        active_tab = 'basic'

    if request.method == 'POST':
        section = request.POST.get('settings_section')
        if section == 'ai':
            values = {
                'SELECTED_AI_MODEL': request.POST.get('ai_model', '').strip(),
                'GOOGLE_API_KEY': request.POST.get('google_api_key', '').strip(),
                'GOOGLE_VISION_API_KEY': request.POST.get('google_vision_api_key', '').strip(),
                'OPENAI_API_KEY': request.POST.get('openai_api_key', '').strip(),
            }
            for key_name, value in values.items():
                config, _ = SystemConfig.objects.get_or_create(key_name=key_name)
                config.value = value
                config.save(update_fields=['value'])
            messages.success(request, "AI 모델 및 API 설정을 저장했습니다.")
            return redirect(f"{reverse_lazy('admin_system_settings')}?tab=ai")
        if section == 'proctor_cleanup':
            if schedule_cleanup_after_admin_login(force=True):
                messages.success(request, "감독 기록 정리를 시작했습니다. 잠시 후 실행 상태를 확인해 주세요.")
            else:
                messages.info(request, "감독 기록 정리가 이미 실행 중입니다.")
            return redirect(f"{reverse_lazy('admin_system_settings')}?tab=basic")

    return render(
        request,
        'accounts/system_settings.html',
        _system_settings_context(
            active_tab,
            proctor_filter=request.GET.get('proctor_status', '') if active_tab == 'basic' else '',
        ),
    )


@login_required
def persona_list(request):
    denied = _deny_non_admin(request)
    if denied:
        return denied
    return redirect(f"{reverse_lazy('admin_system_settings')}?tab=personas")


@login_required
def persona_create(request):
    denied = _deny_non_admin(request)
    if denied:
        return denied
    form_data = {}
    if request.method == 'POST':
        form_data = _persona_form_values(request)
        if not form_data['name'] or not form_data['system_prompt']:
            messages.error(request, "페르소나 이름과 시스템 프롬프트는 필수입니다.")
        else:
            Persona.objects.create(creator=request.user, **form_data)
            messages.success(request, f"'{form_data['name']}' 페르소나를 등록했습니다.")
            return redirect(f"{reverse_lazy('admin_system_settings')}?tab=personas")
    context = _system_settings_context(
        'personas', persona_form_mode='create', form_data=form_data, action='등록'
    )
    return render(request, 'accounts/system_settings.html', context)


@login_required
def persona_update(request, persona_id):
    denied = _deny_non_admin(request)
    if denied:
        return denied
    persona = get_object_or_404(Persona, id=persona_id, creator__isnull=False)
    form_data = None
    if request.method == 'POST':
        form_data = _persona_form_values(request)
        if not form_data['name'] or not form_data['system_prompt']:
            messages.error(request, "페르소나 이름과 시스템 프롬프트는 필수입니다.")
        else:
            for field, value in form_data.items():
                setattr(persona, field, value)
            persona.save()
            messages.success(request, f"'{persona.name}' 페르소나를 수정했습니다.")
            return redirect(f"{reverse_lazy('admin_system_settings')}?tab=personas")
    context = _system_settings_context(
        'personas', persona_form_mode='update', persona=persona,
        form_data=form_data, action='수정'
    )
    return render(request, 'accounts/system_settings.html', context)


@require_POST
@login_required
def persona_delete(request, persona_id):
    denied = _deny_non_admin(request)
    if denied:
        return denied
    persona = get_object_or_404(Persona, id=persona_id, creator__isnull=False)
    name = persona.name
    persona.delete()
    messages.success(request, f"'{name}' 페르소나를 삭제했습니다.")
    return redirect(f"{reverse_lazy('admin_system_settings')}?tab=personas")
