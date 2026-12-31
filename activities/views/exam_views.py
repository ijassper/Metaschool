import json
import hashlib
import uuid
from functools import wraps
from types import SimpleNamespace
from urllib.parse import urlparse

from django.conf import settings
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.db import transaction
from django.utils import timezone
from django.http import JsonResponse
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

# 커스텀 데코레이터 및 모델 임포트
from accounts.decorators import teacher_required
from accounts.models import Student
from ..proctor_storage import proctor_storage_status
from ..models import (
    Activity, Question, Answer, AnswerDraftRevision, AnswerSubmissionReceipt, AnswerSubmissionRevision, AnswerRewriteDraft,
    ActivityStudentScore, FeedbackResult, ProctorEvent, ProctorSession, ProctorSnapshot,
)

LOG_MESSAGES = {
    'IN': '답안지 페이지 입장',
    'SUBMIT': '답안 제출',
    'REWRITE': '피드백 반영 고쳐쓰기 제출',
    'RETURN': '답안지 페이지 입장',
    'RE_EDIT': '답안지 페이지 입장',
    'OUT': 'Alt+Tab 또는 창 전환으로 답안지 페이지 이탈',
    'EXIT': '나가기 버튼을 누르고 답안지 페이지 이탈',
    'COPY': '복사 시도',
    'PASTE': '붙여넣기 시도',
    'CLIPBOARD': '외부 클립보드 내용 차단',
    'RIGHT_CLICK': '우클릭 시도',
    'BACK_BUTTON': '브라우저 뒤로가기 버튼 클릭 시도',
    'AUTO_RECOVERY': '비정상 종료 전 브라우저 임시 답안 자동복구',
}

MAX_NOTEBOOK_PAGES = 100
MAX_NOTEBOOK_PAGE_CHARS = 20000
MAX_DRAFT_REVISIONS = 10
DRAFT_REVISION_MIN_INTERVAL_SECONDS = 60


def writing_step_label(version):
    """Return a student-facing writing sequence label for a submission version."""
    ordinal_names = {
        1: '첫 번째', 2: '두 번째', 3: '세 번째', 4: '네 번째', 5: '다섯 번째',
        6: '여섯 번째', 7: '일곱 번째', 8: '여덟 번째', 9: '아홉 번째', 10: '열 번째',
    }
    return f"{ordinal_names.get(version, f'{version}번째')} 글쓰기"


def normalize_notebook_pages(raw_pages, legacy_content=''):
    """Return a safe list of notebook page strings, preserving legacy notes."""
    if isinstance(raw_pages, str):
        try:
            raw_pages = json.loads(raw_pages)
        except (TypeError, ValueError, json.JSONDecodeError):
            raw_pages = None

    if not isinstance(raw_pages, list):
        raw_pages = [legacy_content or '']

    pages = [str(page or '')[:MAX_NOTEBOOK_PAGE_CHARS] for page in raw_pages[:MAX_NOTEBOOK_PAGES]]
    non_empty_pages = [page for page in pages if page.strip()]
    return non_empty_pages or ['']


def build_answer_snapshot(answer):
    notebook_pages = list(answer.notebook_pages or [])
    return {
        'ans_q1': '' if notebook_pages else (answer.ans_q1 or ''),
        'ans_q2': '' if notebook_pages else (answer.ans_q2 or ''),
        'ans_q3': '' if notebook_pages else (answer.ans_q3 or ''),
        'notebook_pages': notebook_pages,
    }


def submission_revision_action(latest_snapshot, current_snapshot, has_followup):
    """현재 제출을 유지, 덮어쓰기, 새 버전 생성 중 하나로 판정합니다."""
    if latest_snapshot is None:
        return 'CREATE'
    if snapshot_fingerprint(latest_snapshot) == snapshot_fingerprint(current_snapshot):
        return 'UNCHANGED'
    return 'CREATE' if has_followup else 'OVERWRITE'


def record_answer_submission(answer, force_new_version=False):
    """추후활동이 연결된 답안만 동결하고, 그 다음 제출을 새 버전으로 만듭니다."""
    with transaction.atomic():
        locked_answer = Answer.objects.select_for_update().get(pk=answer.pk)
        snapshot = build_answer_snapshot(locked_answer)
        latest_revision = locked_answer.submission_revisions.order_by('-version', '-id').first()
        has_followup = bool(
            latest_revision
            and (
                latest_revision.feedback_sessions.exists()
                or latest_revision.feedback_results.exists()
            )
        )
        action = (
            'CREATE' if force_new_version else submission_revision_action(
                latest_revision.content_snapshot if latest_revision else None,
                snapshot,
                has_followup,
            )
        )
        if action == 'UNCHANGED':
            return latest_revision
        if action == 'OVERWRITE':
            latest_revision.content_snapshot = snapshot
            latest_revision.submitted_at = locked_answer.submitted_at or timezone.now()
            latest_revision.save(update_fields=['content_snapshot', 'submitted_at'])
            return latest_revision

        next_version = (latest_revision.version if latest_revision else 0) + 1
        return AnswerSubmissionRevision.objects.create(
            answer=locked_answer,
            version=next_version,
            content_snapshot=snapshot,
            submitted_at=locked_answer.submitted_at or timezone.now(),
        )


def snapshot_char_count(snapshot):
    notebook_pages = snapshot.get('notebook_pages') or []
    values = notebook_pages or [
        snapshot.get('ans_q1', ''), snapshot.get('ans_q2', ''), snapshot.get('ans_q3', '')
    ]
    return sum(answer_character_count(value) for value in values)


def answer_character_count(value):
    """교사·학생·제출 검증에서 공통으로 사용하는 공백 포함 글자 수입니다."""
    return len(str(value or ''))


def snapshot_fingerprint(snapshot):
    payload = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def answer_server_version(answer):
    """클라이언트 시계와 무관한 서버 발급 답안 버전 토큰을 반환합니다."""
    return answer.updated_at.isoformat() if answer and answer.updated_at else ''


def store_draft_revision_snapshot(answer, snapshot, reason):
    """복구 전후 또는 충돌 답안을 중복 없이 서버 이력에 보존합니다."""
    fingerprint = snapshot_fingerprint(snapshot)
    latest = answer.draft_revisions.order_by('-created_at', '-id').first()
    if latest and latest.fingerprint == fingerprint:
        return latest
    revision = AnswerDraftRevision.objects.create(
        answer=answer,
        content_snapshot=snapshot,
        char_count=snapshot_char_count(snapshot),
        fingerprint=fingerprint,
        save_reason=reason,
    )
    stale_ids = list(
        answer.draft_revisions.order_by('-created_at', '-id')
        .values_list('id', flat=True)[MAX_DRAFT_REVISIONS:]
    )
    if stale_ids:
        AnswerDraftRevision.objects.filter(id__in=stale_ids).delete()
    return revision


def preserve_answer_revision(answer, new_snapshot, requested_reason='PERIODIC'):
    """기존 답안을 필요할 때만 보관해 자동저장 요청 수와 이력 증가를 제한합니다."""
    old_snapshot = build_answer_snapshot(answer)
    old_count = snapshot_char_count(old_snapshot)
    new_count = snapshot_char_count(new_snapshot)
    if old_count == 0 or snapshot_fingerprint(old_snapshot) == snapshot_fingerprint(new_snapshot):
        return None

    is_destructive = old_count >= 100 and new_count <= old_count * 0.5
    last_revision = answer.draft_revisions.order_by('-created_at', '-id').first()
    interval_elapsed = (
        last_revision is None
        or (timezone.now() - last_revision.created_at).total_seconds() >= DRAFT_REVISION_MIN_INTERVAL_SECONDS
    )
    valid_reasons = {value for value, _ in AnswerDraftRevision.SaveReason.choices}
    reason = requested_reason if requested_reason in valid_reasons else AnswerDraftRevision.SaveReason.PERIODIC
    if is_destructive:
        reason = AnswerDraftRevision.SaveReason.DESTRUCTIVE_EDIT
    elif not interval_elapsed and reason != AnswerDraftRevision.SaveReason.MANUAL:
        return None

    fingerprint = snapshot_fingerprint(old_snapshot)
    if last_revision and last_revision.fingerprint == fingerprint:
        return None

    revision = AnswerDraftRevision.objects.create(
        answer=answer,
        content_snapshot=old_snapshot,
        char_count=old_count,
        fingerprint=fingerprint,
        save_reason=reason,
    )
    stale_ids = list(
        answer.draft_revisions.order_by('-created_at', '-id')
        .values_list('id', flat=True)[MAX_DRAFT_REVISIONS:]
    )
    if stale_ids:
        AnswerDraftRevision.objects.filter(id__in=stale_ids).delete()
    return revision


def append_activity_log(answer, action_code, timestamp=None):
    if timestamp is None:
        now = timezone.localtime(timezone.now())
        timestamp = now.strftime('%Y-%m-%d %H:%M:%S')
    message = LOG_MESSAGES.get(action_code, action_code)
    answer.activity_log = (answer.activity_log or "") + f"[{timestamp}] {message}\n"


def log_event(action_name):
    def decorator(view_func):
        @wraps(view_func)
        def wrapped(request, activity_id, *args, **kwargs):
            response = view_func(request, activity_id, *args, **kwargs)
            answer = getattr(request, '_exam_log_answer', None)
            if answer is not None:
                append_activity_log(answer, action_name)
                answer.save(update_fields=['activity_log'])
            return response
        return wrapped
    return decorator


def get_student_for_activity(request, activity):
    if request.user.role != 'STUDENT':
        messages.error(request, "접근할 수 없는 평가입니다.")
        return None, redirect('dashboard')

    student_info = Student.objects.filter(email=request.user.email).first()
    if not student_info:
        messages.error(request, "학생 정보를 찾을 수 없습니다.")
        return None, redirect('dashboard')

    if not activity.target_students.filter(pk=student_info.pk).exists():
        messages.error(request, "본인 대상 평가가 아닙니다.")
        return None, redirect('dashboard')

    return student_info, None


@login_required
@require_POST
def upload_proctor_snapshot(request, activity_id):
    """감독 모드 화면을 제한된 크기와 주기로 저장합니다."""
    activity = get_object_or_404(Activity, id=activity_id)
    student, error_response = get_student_for_activity(request, activity)
    if error_response:
        return JsonResponse({'status': 'error', 'message': '접근 권한이 없습니다.'}, status=403)
    if not activity.proctor_mode:
        return JsonResponse({'status': 'error', 'message': '감독 모드가 활성화되지 않았습니다.'}, status=400)
    from ..proctor_lifecycle import end_expired_capture_sessions
    end_expired_capture_sessions(activity)
    if not activity.proctor_capture_enabled:
        return JsonResponse({'status': 'session_ended', 'message': '감시가 종료되었습니다.'}, status=410)

    uploaded = request.FILES.get('snapshot')
    if not uploaded:
        return JsonResponse({'status': 'error', 'message': '화면 이미지가 없습니다.'}, status=400)
    if uploaded.content_type not in {'image/jpeg', 'image/webp'}:
        return JsonResponse({'status': 'error', 'message': '지원하지 않는 이미지 형식입니다.'}, status=400)
    if uploaded.size > 500 * 1024:
        return JsonResponse({'status': 'error', 'message': '화면 이미지가 너무 큽니다.'}, status=413)

    client_time = parse_datetime(request.POST.get('captured_at', ''))
    if client_time and timezone.is_naive(client_time):
        client_time = timezone.make_aware(client_time)
    with transaction.atomic():
        session = ProctorSession.objects.select_for_update().filter(
            activity=activity, student=student,
        ).first()
        if (
            not session
            or not session.capture_token
            or request.GET.get('capture_token') != session.capture_token
            or session.status == ProctorSession.Status.ENDED
            or not activity.is_attainable
        ):
            return JsonResponse({'status': 'session_ended', 'message': '종료된 응시입니다.'}, status=410)
        if session.status == ProctorSession.Status.DISCONNECTED:
            return JsonResponse({'status': 'capture_paused', 'message': '녹화가 중단된 상태입니다.'}, status=409)
        latest = ProctorSnapshot.objects.filter(activity=activity, student=student).only('created_at').first()
        if latest and (timezone.now() - latest.created_at).total_seconds() < 2:
            return JsonResponse({'status': 'ignored', 'message': '전송 간격이 너무 짧습니다.'}, status=202)
        with proctor_storage_status(uploaded.size) as storage:
            if not storage['allowed']:
                return JsonResponse({'status': 'storage_paused', **storage}, status=507)
            snapshot = ProctorSnapshot.objects.create(
                activity=activity,
                student=student,
                image=uploaded,
                client_captured_at=client_time,
            )
        session.last_seen_at = timezone.now()
        if not session.started_at:
            session.started_at = session.last_seen_at
        if session.status not in {ProctorSession.Status.AWAY, ProctorSession.Status.ENDED}:
            session.status = ProctorSession.Status.RECORDING
        session.save(update_fields=['last_seen_at', 'started_at', 'status', 'updated_at'])
    return JsonResponse({'status': 'success', 'snapshot_id': snapshot.id})


def get_proctor_diagnostics(payload):
    """Keep only non-identifying fields needed to troubleshoot the student app."""
    limits = {
        'app_version': 32,
        'android_version': 32,
        'device_model': 100,
        'capture_scope': 20,
    }
    return {
        field: str(payload.get(field, '')).strip()[:limit]
        for field, limit in limits.items()
    }


def finish_proctor_session_for_answer(answer, ended_at=None):
    """최종 제출된 답안의 감독 세션을 정상 종료 상태로 확정합니다."""
    activity = answer.question.activity
    if not activity.proctor_mode:
        return
    ended_at = ended_at or timezone.now()
    with transaction.atomic():
        session, _ = ProctorSession.objects.select_for_update().get_or_create(
            activity=activity,
            student=answer.student,
        )
        session.status = ProctorSession.Status.ENDED
        session.capture_token = ''
        session.ended_at = ended_at
        session.last_seen_at = ended_at
        session.last_message = ''
        session.save(update_fields=[
            'status', 'capture_token', 'ended_at', 'last_seen_at', 'last_message', 'updated_at',
        ])
        if not session.events.filter(event_type=ProctorEvent.EventType.EXAM_ENDED).exists():
            ProctorEvent.objects.create(
                session=session,
                event_type=ProctorEvent.EventType.EXAM_ENDED,
                client_occurred_at=ended_at,
                message='답안 제출 완료',
            )


@login_required
@require_POST
def report_proctor_event(request, activity_id):
    """학생 앱의 녹화·이탈·복귀 상태를 감사 이력과 현재 세션에 반영합니다."""
    activity = get_object_or_404(Activity, id=activity_id)
    student, error_response = get_student_for_activity(request, activity)
    if error_response:
        return JsonResponse({'status': 'error', 'message': '접근 권한이 없습니다.'}, status=403)
    if not activity.proctor_mode:
        return JsonResponse({'status': 'error', 'message': '감독 모드가 활성화되지 않았습니다.'}, status=400)
    from ..proctor_lifecycle import end_expired_capture_sessions
    end_expired_capture_sessions(activity)
    if not activity.proctor_capture_enabled:
        return JsonResponse({'status': 'session_ended', 'message': '감시가 종료되었습니다.'}, status=410)

    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': '잘못된 요청입니다.'}, status=400)

    event_type = payload.get('event_type', '')
    allowed = {choice for choice, _ in ProctorEvent.EventType.choices}
    if event_type not in allowed:
        return JsonResponse({'status': 'error', 'message': '지원하지 않는 이벤트입니다.'}, status=400)

    client_time = parse_datetime(payload.get('occurred_at', '') or '')
    if client_time and timezone.is_naive(client_time):
        client_time = timezone.make_aware(client_time)
    message = str(payload.get('message', ''))[:255]
    diagnostics = get_proctor_diagnostics(payload)
    now = timezone.now()
    status_map = {
        ProctorEvent.EventType.CAPTURE_STARTED: ProctorSession.Status.RECORDING,
        ProctorEvent.EventType.APP_BACKGROUND: ProctorSession.Status.AWAY,
        ProctorEvent.EventType.APP_FOREGROUND: ProctorSession.Status.RECORDING,
        ProctorEvent.EventType.CAPTURE_STOPPED: ProctorSession.Status.DISCONNECTED,
        ProctorEvent.EventType.EXAM_ENDED: ProctorSession.Status.ENDED,
        ProctorEvent.EventType.ERROR: ProctorSession.Status.ERROR,
    }
    security_map = {
        ProctorEvent.EventType.SECURITY_ACTIVE: ProctorSession.SecurityStatus.SECURE,
        ProctorEvent.EventType.PINNING_RELEASED: ProctorSession.SecurityStatus.PINNING_RELEASED,
        ProctorEvent.EventType.SECURITY_NOT_REQUIRED: ProctorSession.SecurityStatus.NOT_REQUIRED,
    }

    with transaction.atomic():
        session, _ = ProctorSession.objects.select_for_update().get_or_create(
            activity=activity,
            student=student,
        )
        if request.GET.get('capture_token') != session.capture_token or not session.capture_token:
            return JsonResponse({'status': 'session_ended', 'message': '종료된 응시입니다.'}, status=410)
        if (
            session.status == ProctorSession.Status.ENDED
            and event_type in {
                ProctorEvent.EventType.CAPTURE_STARTED,
                ProctorEvent.EventType.APP_BACKGROUND,
                ProctorEvent.EventType.APP_FOREGROUND,
                ProctorEvent.EventType.CAPTURE_STOPPED,
            }
        ):
            return JsonResponse({'status': 'success', 'session_status': session.status})
        if event_type in status_map:
            session.status = status_map[event_type]
        session.last_seen_at = now
        session.last_message = message
        update_fields = ['last_seen_at', 'last_message', 'updated_at']
        if event_type in status_map:
            update_fields.append('status')
        if event_type in security_map:
            session.security_status = security_map[event_type]
            session.security_updated_at = now
            update_fields.extend(['security_status', 'security_updated_at'])
        if event_type == ProctorEvent.EventType.CAPTURE_STARTED and not session.started_at:
            session.started_at = now
            update_fields.append('started_at')
        if event_type == ProctorEvent.EventType.CAPTURE_STARTED:
            for field, value in diagnostics.items():
                if value:
                    setattr(session, field, value)
                    update_fields.append(field)
        elif event_type == ProctorEvent.EventType.APP_BACKGROUND:
            session.left_at = now
            update_fields.append('left_at')
        elif event_type == ProctorEvent.EventType.APP_FOREGROUND:
            session.returned_at = now
            update_fields.append('returned_at')
        elif event_type == ProctorEvent.EventType.EXAM_ENDED:
            session.ended_at = now
            update_fields.append('ended_at')
        session.save(update_fields=update_fields)
        ProctorEvent.objects.create(
            session=session,
            event_type=event_type,
            client_occurred_at=client_time,
            message=message,
        )

    return JsonResponse({'status': 'success', 'session_status': session.status})


def ensure_exam_question(activity):
    questions = Question.objects.filter(activity=activity).order_by('pk')
    existing = questions.first()
    if existing:
        return existing
    # The question FK is not unique. Serialize first visits on the parent row.
    with transaction.atomic():
        locked = Activity.objects.select_for_update().get(pk=activity.pk)
        return questions.select_for_update().first() or Question.objects.create(
            activity=locked, content=locked.question, conditions=locked.conditions or '',
            reference=locked.reference_material or '',
        )


def open_proctor_capture_session(activity, student):
    """Issue a fresh server-side capture lease for this exam page visit."""
    if not activity.proctor_mode or not activity.proctor_capture_enabled:
        return ''
    from ..proctor_lifecycle import end_expired_capture_sessions, CAPTURE_LIMIT
    end_expired_capture_sessions(activity)
    with transaction.atomic():
        session, _ = ProctorSession.objects.select_for_update().get_or_create(
            activity=activity, student=student,
        )
        now = timezone.now()
        if session.started_at and now - session.started_at >= CAPTURE_LIMIT:
            return ''
        session.capture_token = uuid.uuid4().hex
        session.status = ProctorSession.Status.WAITING
        session.ended_at = None
        session.last_seen_at = None
        session.save(update_fields=['capture_token', 'status', 'ended_at', 'last_seen_at', 'updated_at'])
        return session.capture_token


def build_exam_context(request, activity, question, answer=None, exam_started=False, student=None):
    from .chat_views import student_room
    security_state = update_exam_security_session(request, activity)
    is_copy_locked = security_state['is_copy_protected']
    exam_mode = activity.exam_mode
    is_closed_mode = exam_mode.startswith('CLOSED_') or exam_mode == 'CLOSED'
    enable_exit_detection = is_closed_mode
    enable_copy_protection = is_copy_locked

    notebook_pages = []
    if activity.is_notebook:
        notebook_pages = normalize_notebook_pages(
            answer.notebook_pages if answer else None,
            answer.ans_q1 if answer else '',
        )

    return {
        'activity': activity,
        'proctor_retention_days': getattr(settings, 'PROCTOR_RETENTION_DAYS', 30),
        'proctor_capture_token': open_proctor_capture_session(
            activity, student or (answer.student if answer else None),
        ),
        'question': question,
        'answer': answer,
        'student': student or (answer.student if answer else None),
        'notebook_pages': notebook_pages,
        'answer_id': answer.id if answer else '',
        'answer_server_version': answer_server_version(answer),
        'chat_room': student_room(activity, student or (answer.student if answer else None)),
        'exam_started': exam_started,
        'entry_action_url': 're_enter_exam' if answer and answer.submitted_at else 'start_exam',
        'exam_mode': exam_mode,
        'is_closed_mode': is_closed_mode,
        'is_copy_locked': is_copy_locked,
        'IS_COPY_PROTECTED': is_copy_locked,
        'enable_exit_detection': enable_exit_detection,
        'enable_copy_protection': enable_copy_protection,
    }


@login_required
def pdf_viewer(request):
    """Render a same-origin PDF inside the in-page PDF.js viewer."""
    file_url = request.GET.get('file', '').strip()
    parsed_url = urlparse(file_url)
    allowed_prefixes = (
        settings.MEDIA_URL,
        f"/{settings.STATIC_URL.lstrip('/')}",
    )

    if (
        not file_url
        or parsed_url.scheme
        or parsed_url.netloc
        or '..' in parsed_url.path.split('/')
        or not parsed_url.path.lower().endswith('.pdf')
        or not parsed_url.path.startswith(allowed_prefixes)
    ):
        return render(
            request,
            'activities/pdf_viewer.html',
            {'pdf_file_url': '', 'viewer_error': '올바른 PDF 파일 경로가 아닙니다.'},
            status=400,
        )

    return render(
        request,
        'activities/pdf_viewer.html',
        {'pdf_file_url': file_url, 'viewer_error': '', 'embedded_controls': request.GET.get('controls') == 'header'},
    )


def normalized_answer_fields(form_data):
    return tuple(form_data.get(name, '').strip() for name in ('ans_q1', 'ans_q2', 'ans_q3'))


def save_answer_content(answer, activity, form_data):
    answer.ans_q1, answer.ans_q2, answer.ans_q3 = normalized_answer_fields(form_data)

    if activity.is_notebook:
        pages = normalize_notebook_pages(form_data.get('notebook_pages'), answer.ans_q1)
        answer.notebook_pages = pages
        answer.ans_q1 = '\n\n'.join(page.strip() for page in pages if page.strip())
        answer.content = answer.ans_q1
    elif any([answer.ans_q1, answer.ans_q2, answer.ans_q3]):
        answer.content = (
            f"[{activity.q1_title}]\n{answer.ans_q1}\n\n"
            f"[{activity.q2_title}]\n{answer.ans_q2}\n\n"
            f"[{activity.q3_title}]\n{answer.ans_q3}"
        )
    else:
        answer.content = ""


def submitted_answer_char_count(activity, form_data):
    """저장되는 학생 답안의 글자 수를 내부 공백까지 포함해 계산합니다."""
    answers = normalized_answer_fields(form_data)
    if activity.is_notebook:
        answers = normalize_notebook_pages(form_data.get('notebook_pages'), answers[0])
    return sum(answer_character_count(value) for value in answers)


def character_limit_error(activity, current_length):
    if activity.limit_type == 'NONE':
        return ''
    min_len = activity.min_length if activity.limit_type == 'RANGE' else (
        activity.limit_count if activity.limit_type == 'MIN' else 0
    )
    max_len = activity.max_length if activity.limit_type == 'RANGE' else (
        activity.limit_count if activity.limit_type == 'MAX' else 99999
    )
    if current_length < min_len:
        return f'최소 {min_len}자 이상 작성해야 합니다.'
    if current_length > max_len:
        return f'최대 {max_len}자 이내로 작성해야 합니다.'
    return ''


def update_exam_security_session(request, activity):
    """DB의 응시 환경을 현재 학생 세션의 보안 상태로 동기화합니다."""
    security_state = {
        'activity_id': activity.id,
        'exam_mode': activity.exam_mode,
        'is_copy_protected': activity.is_copy_protected,
    }
    request.session['exam_security'] = security_state
    request.session.modified = True
    return security_state

# [1] Student exam/pre-entry page
@login_required
def take_test(request, activity_id):
    activity = get_object_or_404(Activity, id=activity_id)
    activity.sync_schedule_state(save=True)

    student_info, error_response = get_student_for_activity(request, activity)
    if error_response:
        return error_response

    submission_token = request.POST.get('submission_token') if request.method == 'POST' else request.GET.get('submission_token')
    token = None
    if submission_token is not None:
        try:
            token = uuid.UUID(submission_token)
        except (TypeError, ValueError):
            return JsonResponse({'status': 'error', 'message': '제출 확인 번호가 올바르지 않습니다.'}, status=400)
        committed = AnswerSubmissionReceipt.objects.filter(
            answer__student=student_info, answer__question__activity=activity, token=token,
        ).exists()
        if committed or request.method == 'GET':
            return JsonResponse({'status': 'submitted' if committed else 'pending'})

    existing_answer = Answer.objects.filter(student=student_info, question__activity=activity).first()
    if (
        existing_answer
        and existing_answer.submitted_at
        and (
            not activity.allow_edit_after_submission
            or existing_answer.has_followup_on_latest_submission()
        )
    ):
        if token:
            return JsonResponse({'status': 'error', 'message': '이미 제출된 답안입니다.'}, status=409)
        messages.warning(request, "추후활동이 생성된 답안은 일반 수정이 불가능합니다. 상세 결과에서 고쳐쓰기를 이용해 주세요.")
        return redirect('dashboard')

    if not activity.is_attainable:
        if token:
            return JsonResponse({'status': 'error', 'message': '현재 제출할 수 없는 평가 활동입니다.'}, status=403)
        messages.warning(request, "현재 응시할 수 없는 평가 활동입니다")
        return redirect('dashboard')

    question = ensure_exam_question(activity)
    answer = existing_answer

    if request.method == 'POST':
        with transaction.atomic():
            is_exit_submit = request.POST.get('is_exit') == 'true'
            is_final_submit = request.POST.get('is_submit') == 'true' or is_exit_submit
            Student.objects.select_for_update().only('pk').get(pk=student_info.pk)
            if is_final_submit and activity.proctor_mode:
                ProctorSession.objects.select_for_update().get_or_create(
                    activity=activity, student=student_info,
                )
            answer, _ = Answer.objects.select_for_update().get_or_create(student=student_info, question=question)
            if is_final_submit and token and answer.submission_receipts.filter(token=token).exists():
                return JsonResponse({'status': 'submitted'})
            if answer.submitted_at and (
                not activity.allow_edit_after_submission or answer.has_followup_on_latest_submission()
            ):
                if token:
                    return JsonResponse({'status': 'error', 'message': '이미 제출된 답안입니다.'}, status=409)
                return redirect('dashboard')

            if is_final_submit:
                limit_error = character_limit_error(activity, submitted_answer_char_count(activity, request.POST))
                if limit_error:
                    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                        return JsonResponse({'status': 'error', 'message': limit_error}, status=400)
                    save_answer_content(answer, activity, request.POST)
                    messages.error(request, limit_error)
                    context = build_exam_context(
                        request, activity, question, answer=answer, exam_started=True, student=student_info
                    )
                    return render(request, 'activities/take_test.html', context, status=400)

            save_answer_content(answer, activity, request.POST)

            if is_final_submit:
                now = timezone.localtime(timezone.now())
                answer.submitted_at = now
                timestamp = now.strftime('%Y-%m-%d %H:%M:%S')
                if is_exit_submit:
                    append_activity_log(answer, 'EXIT', timestamp)
                else:
                    append_activity_log(answer, 'SUBMIT', timestamp)

            answer.save()

            if is_final_submit:
                record_answer_submission(answer)
                finish_proctor_session_for_answer(answer, answer.submitted_at)
                if token:
                    AnswerSubmissionReceipt.objects.create(answer=answer, token=token)
                    messages.success(request, "답안이 제출되었습니다")
                    return JsonResponse({'status': 'submitted'})
                messages.success(request, "답안이 제출되었습니다")
                return redirect('dashboard')
            return JsonResponse({'status': 'success', 'message': '임시 저장 완료'})

    context = build_exam_context(
        request, activity, question, answer=answer, exam_started=False, student=student_info
    )
    return render(request, 'activities/take_test.html', context)


@login_required
def student_result_detail(request, activity_id):
    """학생 본인에게 응시 내용, 답안, 점수와 교사가 확정한 피드백을 보여줍니다."""
    activity = get_object_or_404(Activity.objects.select_related('teacher'), id=activity_id)
    activity.sync_schedule_state(save=True)
    student_info, error_response = get_student_for_activity(request, activity)
    if error_response:
        return error_response

    answer = (
        Answer.objects.select_related('question', 'student')
        .filter(student=student_info, question__activity=activity)
        .first()
    )
    question = activity.questions.first()
    feedback_results = []
    answer_entries = []
    if answer:
        feedback_queryset = FeedbackResult.objects.filter(
                answer=answer,
                activity=activity,
                student=student_info,
                is_published=True,
            ).order_by('-created_at', '-id')
        feedback_results = list(feedback_queryset)
        answer_revisions = list(answer.submission_revisions.order_by('version', 'id'))
        if not answer_revisions:
            answer_revisions = [SimpleNamespace(
                id=None,
                version=1,
                display_title='답안',
                content_snapshot=build_answer_snapshot(answer),
                submitted_at=answer.submitted_at,
            )]
        score_by_revision = dict(
            ActivityStudentScore.objects.filter(answer_revision__answer=answer)
            .values_list('answer_revision_id', 'score')
        )
        legacy_score = ActivityStudentScore.objects.filter(
            activity=activity,
            student=student_info,
            answer_revision__isnull=True,
        ).values_list('score', flat=True).first()
        feedback_by_revision = {}
        latest_revision = answer_revisions[-1]
        for feedback in feedback_results:
            revision_id = feedback.answer_revision_id or latest_revision.id
            feedback_by_revision.setdefault(revision_id, []).append(feedback)
        latest_has_followup = answer.has_followup_on_latest_submission()
        for revision_index, revision in enumerate(answer_revisions):
            snapshot = dict(revision.content_snapshot or {})
            notebook_pages = []
            if activity.is_notebook:
                notebook_pages = normalize_notebook_pages(
                    snapshot.get('notebook_pages'), snapshot.get('ans_q1', '')
                )
                snapshot['notebook_pages'] = notebook_pages
            entry_feedbacks = feedback_by_revision.get(revision.id, [])
            can_rewrite = any(item.is_rewrite_assigned for item in entry_feedbacks)
            rewrite_draft_snapshot = {}
            rewrite_notebook_pages = [''] * len(notebook_pages)
            if can_rewrite and revision.id:
                draft = AnswerRewriteDraft.objects.filter(
                    answer=answer, base_revision=revision
                ).first()
                if draft:
                    rewrite_draft_snapshot = dict(draft.content_snapshot or {})
                    if activity.is_notebook:
                        rewrite_notebook_pages = normalize_notebook_pages(
                            rewrite_draft_snapshot.get('notebook_pages'), ''
                        )
            is_latest = revision_index == len(answer_revisions) - 1
            display_title = (
                '최초 답안' if revision.version == 1
                else f'고쳐쓰기{revision.version - 1}'
            )
            answer_entries.append({
                'target': f'answer-{revision.id or "legacy"}',
                'revision': revision,
                'title': display_title,
                'snapshot': snapshot,
                'notebook_pages': notebook_pages,
                'feedbacks': entry_feedbacks,
                'is_latest': is_latest,
                'can_rewrite': can_rewrite,
                'rewrite_completed': can_rewrite and not is_latest,
                'can_edit': is_latest and not latest_has_followup and activity.can_student_enter(answer),
                'next_writing_label': writing_step_label(revision.version + 1),
                'score': score_by_revision.get(
                    revision.id,
                    legacy_score if is_latest else None,
                ),
                'rewrite_draft_snapshot': rewrite_draft_snapshot,
                'rewrite_notebook_pages': rewrite_notebook_pages,
            })
        unread_ids = [feedback.id for feedback in feedback_results if not feedback.is_read]
        if unread_ids:
            first_read_at = timezone.now()
            FeedbackResult.objects.filter(id__in=unread_ids, is_read=False).update(
                is_read=True,
                read_at=first_read_at,
            )
            for feedback in feedback_results:
                if feedback.id in unread_ids:
                    feedback.is_read = True
                    feedback.read_at = first_read_at
    return render(request, 'activities/student_result_detail.html', {
        'activity': activity,
        'question': question,
        'answer': answer,
        'student': student_info,
        'feedback_results': feedback_results,
        'answer_entries': answer_entries,
    })


@require_POST
@login_required
def update_submitted_answer(request, activity_id):
    """Allow a student to revise only the latest answer before feedback is assigned."""
    activity = get_object_or_404(Activity, id=activity_id)
    activity.sync_schedule_state(save=True)
    student_info, error_response = get_student_for_activity(request, activity)
    if error_response:
        return JsonResponse({'status': 'error', 'message': '수정 권한이 없습니다.'}, status=403)
    if not activity.is_attainable:
        return JsonResponse({'status': 'error', 'message': '현재 답안을 수정할 수 없습니다.'}, status=403)

    with transaction.atomic():
        answer = (
            Answer.objects.select_for_update()
            .filter(student=student_info, question__activity=activity, submitted_at__isnull=False)
            .first()
        )
        if not answer:
            return JsonResponse({'status': 'error', 'message': '제출된 답안을 찾을 수 없습니다.'}, status=404)
        if not activity.allow_edit_after_submission or answer.has_followup_on_latest_submission():
            return JsonResponse(
                {'status': 'error', 'message': '선생님 피드백 또는 추후활동이 등록된 답안은 수정할 수 없습니다.'},
                status=403,
            )

        limit_error = character_limit_error(activity, submitted_answer_char_count(activity, request.POST))
        if limit_error:
            return JsonResponse({'status': 'error', 'message': limit_error}, status=400)

        save_answer_content(answer, activity, request.POST)
        answer.submitted_at = timezone.now()
        append_activity_log(answer, 'RE_EDIT')
        answer.save()
        revision = record_answer_submission(answer)

    return JsonResponse({
        'status': 'success',
        'message': '답안을 수정했습니다.',
        'revision': {'id': revision.id, 'version': revision.version},
    })


@require_POST
@login_required
def mark_activity_opened(request, activity_id):
    """신규 활동 카드를 연 학생의 빈 답안 레코드를 만들어 신규 강조를 해제합니다."""
    activity = get_object_or_404(Activity, id=activity_id)
    activity.sync_schedule_state(save=True)
    student_info, error_response = get_student_for_activity(request, activity)
    if error_response:
        return JsonResponse({'status': 'error', 'message': '접근 권한이 없습니다.'}, status=403)
    if not activity.is_attainable:
        return JsonResponse({'status': 'error', 'message': '현재 응시할 수 없는 활동입니다.'}, status=403)
    question = ensure_exam_question(activity)
    answer, created = Answer.objects.get_or_create(student=student_info, question=question)
    return JsonResponse({'status': 'success', 'answer_id': answer.id, 'created': created})


@require_POST
@login_required
def mark_activity_feedback_read(request, activity_id):
    """학생이 결과 페이지를 여는 즉시 공개 피드백을 읽음 처리합니다."""
    activity = get_object_or_404(Activity, id=activity_id)
    student_info, error_response = get_student_for_activity(request, activity)
    if error_response:
        return JsonResponse({'status': 'error', 'message': '접근 권한이 없습니다.'}, status=403)
    read_at = timezone.now()
    updated = FeedbackResult.objects.filter(
        activity=activity,
        student=student_info,
        is_published=True,
        is_read=False,
    ).update(is_read=True, read_at=read_at)
    return JsonResponse({'status': 'success', 'updated': updated})


def rewrite_assignment_exists(answer, activity, student_info, latest_revision):
    feedbacks = FeedbackResult.objects.filter(
        answer=answer, activity=activity, student=student_info,
        is_published=True, is_rewrite_assigned=True,
    )
    if latest_revision:
        feedbacks = feedbacks.filter(answer_revision=latest_revision)
    else:
        feedbacks = feedbacks.filter(answer_revision__isnull=True)
    return feedbacks.exists()


@require_POST
@login_required
def save_answer_rewrite_draft(request, activity_id):
    """고쳐쓰기 원본을 변경하지 않고 학생별 임시 글만 저장합니다."""
    activity = get_object_or_404(Activity, id=activity_id)
    student_info, error_response = get_student_for_activity(request, activity)
    if error_response:
        return JsonResponse({'status': 'error', 'message': '저장 권한이 없습니다.'}, status=403)

    with transaction.atomic():
        answer = (
            Answer.objects.select_for_update()
            .filter(student=student_info, question__activity=activity, submitted_at__isnull=False)
            .first()
        )
        if not answer:
            return JsonResponse({'status': 'error', 'message': '제출된 답안을 찾을 수 없습니다.'}, status=404)
        base_revision_id = request.POST.get('base_revision_id', '')
        base_revision = (
            answer.submission_revisions.filter(id=base_revision_id).first()
            if base_revision_id else answer.latest_submission_revision()
        )
        if not base_revision:
            return JsonResponse({'status': 'error', 'message': '고쳐쓸 답안 버전을 찾을 수 없습니다.'}, status=404)
        if not rewrite_assignment_exists(answer, activity, student_info, base_revision):
            return JsonResponse({'status': 'error', 'message': '고쳐쓰기 과제가 없습니다.'}, status=403)

        if activity.is_notebook:
            pages = normalize_notebook_pages(request.POST.get('notebook_pages'), '')
            snapshot = {'notebook_pages': pages}
        else:
            snapshot = {
                key: request.POST.get(key, '')
                for key in ('ans_q1', 'ans_q2', 'ans_q3')
            }
            if any(len(value) > 100000 for value in snapshot.values()):
                return JsonResponse(
                    {'status': 'error', 'message': '임시저장 답안은 문항당 10만 자 이내로 작성해 주세요.'},
                    status=400,
                )
        draft, _ = AnswerRewriteDraft.objects.update_or_create(
            answer=answer,
            defaults={'base_revision': base_revision, 'content_snapshot': snapshot},
        )
    return JsonResponse({'status': 'success', 'saved_at': draft.updated_at.isoformat()})


@require_POST
@login_required
def submit_answer_rewrite(request, activity_id):
    """공개된 최신 피드백을 반영한 학생 답안을 새 제출 버전으로 저장합니다."""
    activity = get_object_or_404(Activity, id=activity_id)
    student_info, error_response = get_student_for_activity(request, activity)
    if error_response:
        return JsonResponse({'status': 'error', 'message': '제출 권한이 없습니다.'}, status=403)

    with transaction.atomic():
        answer = (
            Answer.objects.select_for_update()
            .filter(student=student_info, question__activity=activity, submitted_at__isnull=False)
            .first()
        )
        if not answer:
            return JsonResponse({'status': 'error', 'message': '제출된 답안을 찾을 수 없습니다.'}, status=404)

        base_revision_id = request.POST.get('base_revision_id', '')
        base_revision = (
            answer.submission_revisions.filter(id=base_revision_id).first()
            if base_revision_id else answer.latest_submission_revision()
        )
        if not base_revision:
            return JsonResponse({'status': 'error', 'message': '고쳐쓸 답안 버전을 찾을 수 없습니다.'}, status=404)
        if not rewrite_assignment_exists(answer, activity, student_info, base_revision):
            return JsonResponse(
                {'status': 'error', 'message': '교사가 선택한 답안에 고쳐쓰기 과제를 배부하지 않았습니다.'},
                status=403,
            )

        limit_error = character_limit_error(activity, submitted_answer_char_count(activity, request.POST))
        if limit_error:
            return JsonResponse({'status': 'error', 'message': limit_error}, status=400)

        save_answer_content(answer, activity, request.POST)
        answer.submitted_at = timezone.now()
        append_activity_log(answer, 'REWRITE')
        answer.save()
        revision = record_answer_submission(answer, force_new_version=True)
        AnswerRewriteDraft.objects.filter(answer=answer, base_revision=base_revision).delete()

    return JsonResponse({
        'status': 'success',
        'message': f'{revision.display_title}으로 고쳐쓰기가 제출되었습니다.',
        'revision': {'id': revision.id, 'version': revision.version, 'title': revision.display_title},
    })


@require_POST
@login_required
def save_answer_draft(request, activity_id):
    """Save student work without navigation or activity-log side effects."""
    activity = get_object_or_404(Activity, id=activity_id)
    activity.sync_schedule_state(save=True)
    student_info, error_response = get_student_for_activity(request, activity)
    if error_response:
        return JsonResponse({'status': 'error', 'message': '저장 권한이 없습니다.'}, status=403)
    if not activity.is_attainable:
        return JsonResponse({'status': 'error', 'message': '현재 임시 저장할 수 없습니다.'}, status=403)

    question = ensure_exam_question(activity)
    requested_reason = request.POST.get(
        'draft_save_reason', AnswerDraftRevision.SaveReason.PERIODIC
    )
    base_server_version = request.POST.get('base_server_version', '')

    new_notebook_pages = (
        normalize_notebook_pages(
            request.POST.get('notebook_pages'),
            request.POST.get('ans_q1', ''),
        ) if activity.is_notebook else []
    )
    new_snapshot = {
        'ans_q1': '' if new_notebook_pages else request.POST.get('ans_q1', '').strip(),
        'ans_q2': '' if new_notebook_pages else request.POST.get('ans_q2', '').strip(),
        'ans_q3': '' if new_notebook_pages else request.POST.get('ans_q3', '').strip(),
        'notebook_pages': new_notebook_pages,
    }

    with transaction.atomic():
        Student.objects.select_for_update().only('pk').get(pk=student_info.pk)
        answer = (
            Answer.objects.select_for_update()
            .filter(student=student_info, question=question)
            .first()
        )
        created = answer is None
        if created:
            answer = Answer.objects.create(student=student_info, question=question)

        if answer.submitted_at and (
            not activity.allow_edit_after_submission or answer.has_followup_on_latest_submission()
        ):
            return JsonResponse({'status': 'error', 'message': '제출이 완료되어 수정할 수 없습니다.'}, status=403)

        current_server_version = '' if created else answer_server_version(answer)
        if base_server_version != current_server_version:
            if snapshot_fingerprint(new_snapshot) != snapshot_fingerprint(build_answer_snapshot(answer)):
                store_draft_revision_snapshot(
                    answer,
                    new_snapshot,
                    AnswerDraftRevision.SaveReason.CONFLICT_BACKUP,
                )
            return JsonResponse({
                'status': 'conflict',
                'message': '다른 저장본이 확인되어 서버 답안을 유지했습니다.',
                'server_version': answer_server_version(answer),
                'server_snapshot': build_answer_snapshot(answer),
            }, status=409)

        is_auto_recovery = requested_reason == AnswerDraftRevision.SaveReason.AUTO_RECOVERY
        if is_auto_recovery:
            store_draft_revision_snapshot(
                answer,
                build_answer_snapshot(answer),
                AnswerDraftRevision.SaveReason.AUTO_RECOVERY,
            )
        else:
            preserve_answer_revision(answer, new_snapshot, requested_reason)

        save_answer_content(answer, activity, request.POST)
        if is_auto_recovery:
            append_activity_log(answer, 'AUTO_RECOVERY')
        answer.updated_at = timezone.now()
        update_fields = ['ans_q1', 'ans_q2', 'ans_q3', 'notebook_pages', 'content', 'updated_at']
        if is_auto_recovery:
            update_fields.append('activity_log')
        answer.save(update_fields=update_fields)

        if is_auto_recovery:
            store_draft_revision_snapshot(
                answer,
                build_answer_snapshot(answer),
                AnswerDraftRevision.SaveReason.AUTO_RECOVERY,
            )

        return JsonResponse({
            'status': 'success',
            'message': '임시저장이 완료되었습니다.',
            'answer_id': answer.id,
            'server_version': answer_server_version(answer),
        })


@require_GET
@login_required
def draft_revision_list(request, activity_id):
    activity = get_object_or_404(Activity, id=activity_id)
    student_info, error_response = get_student_for_activity(request, activity)
    if error_response:
        return JsonResponse({'status': 'error', 'message': '조회 권한이 없습니다.'}, status=403)
    answer = Answer.objects.filter(student=student_info, question__activity=activity).first()
    if not answer:
        return JsonResponse({'status': 'success', 'revisions': []})
    revisions = list(
        answer.draft_revisions.order_by('-created_at', '-id')[:MAX_DRAFT_REVISIONS]
    )
    return JsonResponse({
        'status': 'success',
        'revisions': [
            {
                'id': revision.id,
                'created_at': revision.created_at.isoformat(),
                'char_count': revision.char_count,
                'reason': revision.save_reason,
            }
            for revision in revisions
        ],
    })


@require_GET
@login_required
def draft_revision_detail(request, activity_id, revision_id):
    activity = get_object_or_404(Activity, id=activity_id)
    student_info, error_response = get_student_for_activity(request, activity)
    if error_response:
        return JsonResponse({'status': 'error', 'message': '조회 권한이 없습니다.'}, status=403)
    revision = get_object_or_404(
        AnswerDraftRevision.objects.select_related('answer', 'answer__question'),
        id=revision_id,
        answer__student=student_info,
        answer__question__activity=activity,
    )
    return JsonResponse({
        'status': 'success',
        'revision': {
            'id': revision.id,
            'created_at': revision.created_at.isoformat(),
            'char_count': revision.char_count,
            'snapshot': revision.content_snapshot,
        },
    })


@require_POST
@login_required
@log_event("답안지 페이지 입장")
def start_exam(request, activity_id):
    activity = get_object_or_404(Activity, id=activity_id)
    activity.sync_schedule_state(save=True)
    student_info, error_response = get_student_for_activity(request, activity)
    if error_response:
        return JsonResponse({'status': 'error', 'message': 'forbidden'}, status=403)
    if not activity.is_attainable:
        return JsonResponse({'status': 'error', 'message': 'unavailable'}, status=403)

    question = ensure_exam_question(activity)
    answer, _ = Answer.objects.get_or_create(student=student_info, question=question)
    if answer.submitted_at and answer.has_followup_on_latest_submission():
        return JsonResponse({'status': 'error', 'message': 'followup_locked'}, status=403)
    request._exam_log_answer = answer
    return JsonResponse({'status': 'success', 'answer_id': answer.id})


@require_POST
@login_required
@log_event("답안지 페이지 입장")
def re_enter_exam(request, activity_id):
    activity = get_object_or_404(Activity, id=activity_id)
    activity.sync_schedule_state(save=True)
    student_info, error_response = get_student_for_activity(request, activity)
    if error_response:
        return JsonResponse({'status': 'error', 'message': 'forbidden'}, status=403)
    if not activity.is_attainable or not activity.allow_edit_after_submission:
        return JsonResponse({'status': 'error', 'message': 'unavailable'}, status=403)

    question = ensure_exam_question(activity)
    answer = Answer.objects.filter(student=student_info, question=question, submitted_at__isnull=False).first()
    if not answer:
        return JsonResponse({'status': 'error', 'message': 'submitted answer not found'}, status=404)
    if answer.has_followup_on_latest_submission():
        return JsonResponse({'status': 'error', 'message': 'followup_locked'}, status=403)

    request._exam_log_answer = answer
    return JsonResponse({'status': 'success', 'answer_id': answer.id})

# [2] Security and activity log API
@login_required
def log_activity(request):
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            answer_id = data.get('answer_id')
            log_type = data.get('type')
            allowed_log_types = {
                'OUT', 'EXIT', 'COPY', 'PASTE', 'CLIPBOARD', 'RIGHT_CLICK', 'BACK_BUTTON'
            }
            if log_type not in allowed_log_types:
                return JsonResponse({'status': 'ignored'})
            
            with transaction.atomic():
                answer = Answer.objects.select_related('question__activity').get(id=answer_id)
                if log_type in ['OUT', 'EXIT', 'BACK_BUTTON'] and answer.question.activity.proctor_mode:
                    ProctorSession.objects.select_for_update().get_or_create(
                        activity=answer.question.activity, student=answer.student,
                    )
                answer = Answer.objects.select_for_update().get(id=answer_id)

                now = timezone.localtime(timezone.now())
                timestamp = now.strftime('%Y-%m-%d %H:%M:%S')
                append_activity_log(answer, log_type, timestamp)
                # 보안 이벤트는 제출 요청이 아닙니다. 실제 제출은 답안 본문을 받은
                # take_test/submit_answer_rewrite 경로에서만 기록합니다.
                answer.save(update_fields=['activity_log'])
            
            return JsonResponse({'status': 'success'})
        except Exception as e:
            return JsonResponse({'status': 'error', 'message': str(e)}, status=400)
    return JsonResponse({'status': 'error'}, status=405)

# [3] 결시 사유 업데이트 API
@login_required
@teacher_required
def update_absence(request):
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            student_id = data.get('student_id')
            activity_id = data.get('activity_id')
            absence_value = data.get('value')

            activity = get_object_or_404(Activity, id=activity_id)
            question = activity.questions.first()
            student = get_object_or_404(Student, id=student_id)

            # 1. 답안지가 있는지 확인
            answer = Answer.objects.filter(student=student, question=question).first()

            if not answer:
                # 2. 없으면 새로 생성 (이때 content를 ' ' 공백으로라도 채워줍니다)
                answer = Answer.objects.create(
                    student=student,
                    question=question,
                    content=" ", # 빈 문자열 대신 공백 하나 넣어서 에러 방지
                    absence_type=absence_value
                )
            else:
                # 3. 있으면 결시 사유만 업데이트
                answer.absence_type = absence_value
                answer.save()
            
            return JsonResponse({'status': 'success'})
        except Exception as e:
            return JsonResponse({'status': 'error', 'message': str(e)})
            
    return JsonResponse({'status': 'fail'})
