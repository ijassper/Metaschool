# 제출 현황 및 답안 관리 (activity_result, answer_detail 등)

import json
from types import SimpleNamespace
from urllib.parse import urlencode
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.db import transaction
from django.db.models import Count, F, OuterRef, Q, Subquery
from django.http import FileResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

# 커스텀 데코레이터 및 모델 임포트
from accounts.decorators import teacher_required
from accounts.models import Persona, Student
from ..proctor_storage import proctor_storage_status
from ..proctor_lifecycle import end_capture_sessions, end_expired_capture_sessions
from ..models import (
    Activity, Answer, ActivityStudentScore, FeedbackResult, FeedbackSession,
    ProctorSession, ProctorSnapshot, submission_snapshot_content,
)
from .main_views import get_accessible_students


def parse_quick_score(value):
    if isinstance(value, bool):
        raise ValueError('invalid score')
    score = int(value)
    if score < 0 or score > 5:
        raise ValueError('invalid score')
    return score


def writing_version_title(version):
    labels = {
        1: '첫번째', 2: '두번째', 3: '세번째', 4: '네번째', 5: '다섯번째',
        6: '여섯번째', 7: '일곱번째', 8: '여덟번째', 9: '아홉번째', 10: '열번째',
    }
    return f"{labels.get(version, f'{version}번째')} 글쓰기"


PROCTOR_LIVE_SECONDS = 10
PROCTOR_DELAYED_SECONDS = 30


def get_proctor_activity_for_user(user, activity_id):
    activities = Activity.objects.all()
    if not (getattr(user, 'is_superuser', False) or getattr(user, 'role', None) == 'ADMIN'):
        activities = activities.filter(teacher=user)
    return get_object_or_404(activities, id=activity_id)


def get_proctor_connection_state(status, latest_snapshot_at, now=None, submitted_at=None):
    """Return a teacher-facing state based on explicit events and recent server receipts."""
    if submitted_at and (
        status in {None, ProctorSession.Status.ENDED}
        or not latest_snapshot_at
        or latest_snapshot_at <= submitted_at
    ):
        return 'SUBMITTED'
    explicit_states = {
        ProctorSession.Status.AWAY: 'AWAY',
        ProctorSession.Status.DISCONNECTED: 'STOPPED',
        ProctorSession.Status.ERROR: 'ERROR',
        ProctorSession.Status.ENDED: 'ENDED',
    }
    if status in explicit_states:
        return explicit_states[status]
    if status == ProctorSession.Status.WAITING:
        return 'WAITING'
    if not latest_snapshot_at:
        return 'NONE'
    age_seconds = max(0, ((now or timezone.now()) - latest_snapshot_at).total_seconds())
    if age_seconds <= PROCTOR_LIVE_SECONDS:
        return 'LIVE'
    if age_seconds <= PROCTOR_DELAYED_SECONDS:
        return 'DELAYED'
    return 'STOPPED'

def activity_result_students(activity):
    students = activity.target_students.all().order_by('grade', 'class_no', 'number')
    return students if students.exists() else get_accessible_students(activity.teacher)


# [1] 제출 현황(답안) 목록 페이지
@login_required
@teacher_required
def activity_result(request, activity_id, template_name='activities/activity_result.html'):
    activity = get_object_or_404(Activity, id=activity_id, teacher=request.user)
    
    # 1. [항상 실행] 필터 메뉴 구성을 위한 '전체 대상 학생' 가져오기
    all_students_for_filter = activity_result_students(activity)

    # 2. [항상 실행] filter_data 변수 초기화 및 생성
    # 이 부분이 if문 밖에 있어야 NameError가 나지 않습니다.
    temp_data = {}
    for s in all_students_for_filter:
        g = s.grade
        c = s.class_no
        if g not in temp_data: temp_data[g] = []
        if c not in temp_data[g]: temp_data[g].append(c)
    
    filter_data = [] # 여기서 변수가 확실히 생성됩니다.
    for g in sorted(temp_data.keys()):
        filter_data.append({
            'grade': g,
            'classes': sorted(list(set(temp_data[g])))
        })

    # 3. 검색 조건 처리
    selected_targets = request.GET.getlist('target') 
    name_query = request.GET.get('q', '')
    show_all = request.GET.get('show_all') == '1'

    # 4. [선택적 실행] 목록 데이터 필터링
    if not selected_targets and not name_query and not show_all:
        target_students = Student.objects.none() # 최초 진입 시 데이터 없음
    else:
        target_students = all_students_for_filter
        if selected_targets:
            q_objects = Q()
            for t in selected_targets:
                if '_' in t:
                    g, c = t.split('_')
                    q_objects |= Q(grade=g, class_no=c)
            target_students = target_students.filter(q_objects)

        if name_query:
            target_students = target_students.filter(name__contains=name_query)

    # 6. 제출 현황 정리
    submission_list = []
    question = activity.questions.first()
    is_deadline_passed = bool(activity.deadline and timezone.now() > activity.deadline)
    legacy_score_by_student = dict(
        ActivityStudentScore.objects.filter(
            activity=activity,
            student__in=target_students,
            answer_revision__isnull=True,
        ).values_list('student_id', 'score')
    )

    target_students = list(target_students)
    # Count each student's own posts across current and archived rooms.
    chat_by_student = {}
    if target_students:
        room_counts = activity.chat_rooms.filter(
            members__in=target_students,
        ).values('pk', 'members__pk', 'archived', 'created_at').annotate(
            sent=Count('messages', filter=Q(messages__author__email=F('members__email'),
                                            messages__author__role='STUDENT')),
        ).order_by('archived', '-created_at', '-pk')
        for row in room_counts:
            chat = chat_by_student.setdefault(row['members__pk'], {'room': row['pk'], 'count': 0})
            chat['count'] += row['sent']

    answers_by_student_id = {
        answer.student_id: answer
        for answer in Answer.objects.filter(
            student__in=target_students,
            question=question,
        ).select_related('question__activity').prefetch_related('submission_revisions__quick_scores')
    }

    for student in target_students:
        answer = answers_by_student_id.get(student.id)
        status = "미응시"
        submitted_at = "-"
        answer_id = None
        content = ""  # [추가] 답안 내용을 담을 변수
        note = ""
        absence = ""
        score_entries = []

        log_data = ""
        if answer:
            answer_id = answer.id
            note = answer.note
            absence = answer.absence_type
            log_data = answer.activity_log 
            content = answer.display_content
            
            status = answer.participation_status(deadline_passed=is_deadline_passed)
            if answer.submitted_at:
                submitted_at = answer.submitted_at
            revisions = list(answer.submission_revisions.all())
            latest_revision = revisions[-1] if revisions else None
            for revision in revisions:
                quick_score = next(iter(revision.quick_scores.all()), None)
                revision_score = quick_score.score if quick_score else None
                if len(revisions) == 1 and revision is latest_revision and revision_score is None:
                    revision_score = legacy_score_by_student.get(
                        student.id,
                        answer.score if answer.score is not None else None,
                    )
                score_entries.append({
                    'revision_id': revision.id,
                    'title': writing_version_title(revision.version),
                    'short_title': f'{revision.version}차',
                    'score': revision_score,
                })
            if not score_entries and answer.submitted_at:
                score_entries.append({
                    'revision_id': '',
                    'title': writing_version_title(1),
                    'short_title': '1차',
                    'score': legacy_score_by_student.get(
                        student.id,
                        answer.score if answer.score is not None else None,
                    ),
                })
            version_score = score_entries[-1]['score'] if score_entries else None
        else:
            status = "미응시"
            version_score = None
        
        submission_list.append({
            'student': student,
            'chat': chat_by_student.get(student.pk),
            'status': status,
            'submitted_at': submitted_at,
            'answer_id': answer_id,
            'note': note,
            'absence': absence,
            'activity_log': log_data,
            'content': content, # [핵심 추가] 리스트에 담아서 템플릿으로 전달
            'score_entries': score_entries,
            'visible_score_entries': score_entries[:2],
            'hidden_score_count': max(0, len(score_entries) - 2),
            'score': version_score if version_score is not None else legacy_score_by_student.get(
                student.id,
                answer.score if answer and answer.score is not None else None,
            ),
        })

    context = {
        'activity': activity,
        'has_proctor_recordings': activity.proctor_snapshots.exists(),
        'submission_list': submission_list,
        'filter_data': filter_data,
        'selected_targets': selected_targets,
        'current_q': name_query,
        'personas': Persona.objects.filter(
            Q(creator__isnull=True) | Q(creator=request.user)
        ).select_related('creator'),
    }
    return render(request, template_name, context)


@never_cache
@login_required
@teacher_required
@require_GET
def activity_draft_preview(request, activity_id, student_id):
    activity = get_object_or_404(Activity, id=activity_id, teacher=request.user)
    students = activity_result_students(activity)
    answer = get_object_or_404(
        Answer.objects.select_related('question__activity'),
        student_id=student_id,
        student__in=students,
        question=activity.questions.first(),
    )
    deadline_passed = bool(activity.deadline and timezone.now() > activity.deadline)
    status = answer.participation_status(deadline_passed=deadline_passed)
    if status != '응시 중':
        return JsonResponse({'status': status})

    content = answer.display_content
    return JsonResponse({
        'status': status,
        'content': content,
        'updated_at': answer.updated_at.isoformat() if content else None,
    })


@login_required
@teacher_required
def proctor_monitor(request, activity_id):
    activity = get_proctor_activity_for_user(request.user, activity_id)
    if not activity.proctor_mode:
        messages.warning(request, '감독 모드가 활성화된 활동이 아닙니다.')
        return redirect('activity_result', activity_id=activity.id)
    return render(request, 'activities/proctor_monitor.html', {
        'activity': activity,
        'is_activity_owner': activity.teacher_id == request.user.id,
    })


@login_required
@teacher_required
@require_POST
def proctor_capture_toggle(request, activity_id):
    activity = get_object_or_404(Activity, id=activity_id, teacher=request.user, proctor_mode=True)
    with transaction.atomic():
        activity.proctor_capture_enabled = not activity.proctor_capture_enabled
        activity.save(update_fields=['proctor_capture_enabled'])
        if not activity.proctor_capture_enabled:
            end_capture_sessions([activity], '교사 감시 종료')
    return JsonResponse({
        'status': 'success',
        'capture_enabled': activity.proctor_capture_enabled,
        'message': '감시를 재시작했습니다. 학생은 응시 화면에 다시 입장해야 녹화가 시작됩니다.'
        if activity.proctor_capture_enabled else '전체 학생 화면 수신을 종료했습니다. 평가 응시는 계속 가능합니다.',
    })


@login_required
@teacher_required
@require_GET
def proctor_feed(request, activity_id):
    activity = get_proctor_activity_for_user(request.user, activity_id)
    activity_open = activity.is_attainable
    if not activity_open:
        end_capture_sessions([activity], '평가 종료')
    end_expired_capture_sessions(activity)
    latest = ProctorSnapshot.objects.filter(
        activity=activity, student_id=OuterRef('pk')
    ).order_by('-created_at', '-id')
    session = ProctorSession.objects.filter(activity=activity, student_id=OuterRef('pk'))
    submitted_answer = Answer.objects.filter(
        question__activity=activity,
        student_id=OuterRef('pk'),
        submitted_at__isnull=False,
    ).order_by('-submitted_at', '-id')
    students = activity.target_students.annotate(
        latest_snapshot_id=Subquery(latest.values('id')[:1]),
        latest_snapshot_at=Subquery(latest.values('created_at')[:1]),
        proctor_status=Subquery(session.values('status')[:1]),
        proctor_status_at=Subquery(session.values('updated_at')[:1]),
        proctor_message=Subquery(session.values('last_message')[:1]),
        proctor_app_version=Subquery(session.values('app_version')[:1]),
        proctor_android_version=Subquery(session.values('android_version')[:1]),
        proctor_device_model=Subquery(session.values('device_model')[:1]),
        proctor_capture_scope=Subquery(session.values('capture_scope')[:1]),
        proctor_security_status=Subquery(session.values('security_status')[:1]),
        proctor_security_updated_at=Subquery(session.values('security_updated_at')[:1]),
        answer_submitted_at=Subquery(submitted_answer.values('submitted_at')[:1]),
    ).order_by('grade', 'class_no', 'number', 'name')
    with proctor_storage_status() as storage:
        storage_status = storage
    now = timezone.now()
    student_rows = []
    for student in students:
        connection_state = get_proctor_connection_state(
            student.proctor_status, student.latest_snapshot_at, now, student.answer_submitted_at,
        )
        screen_visible = (
            activity_open and activity.proctor_capture_enabled
            and connection_state not in {'ENDED', 'SUBMITTED'}
        )
        student_rows.append({
            'id': student.id,
            'name': student.name,
            'grade': student.grade,
            'class_no': student.class_no,
            'number': student.number,
            'snapshot_id': student.latest_snapshot_id if screen_visible else None,
            'captured_at': student.latest_snapshot_at.isoformat() if student.latest_snapshot_at else None,
            'image_url': reverse('proctor_snapshot_image', args=[student.latest_snapshot_id]) if screen_visible and student.latest_snapshot_id else None,
            'proctor_status': student.proctor_status,
            'proctor_status_at': student.proctor_status_at.isoformat() if student.proctor_status_at else None,
            'proctor_message': student.proctor_message or '',
            'connection_state': connection_state,
            'answer_submitted_at': student.answer_submitted_at.isoformat() if student.answer_submitted_at else None,
            'security_status': student.proctor_security_status or ProctorSession.SecurityStatus.UNKNOWN,
            'security_updated_at': student.proctor_security_updated_at.isoformat() if student.proctor_security_updated_at else None,
            'diagnostics': {
                'app_version': student.proctor_app_version or '',
                'android_version': student.proctor_android_version or '',
                'device_model': student.proctor_device_model or '',
                'capture_scope': student.proctor_capture_scope or '',
            },
        })
    return JsonResponse({
        'status': 'success',
        'activity_open': activity_open,
        'capture_enabled': activity.proctor_capture_enabled,
        'storage': storage_status,
        'server_time': now.isoformat(),
        'students': student_rows,
    })


@login_required
@teacher_required
@require_GET
def proctor_snapshot_image(request, snapshot_id):
    snapshots = ProctorSnapshot.objects.select_related('activity')
    if not (getattr(request.user, 'is_superuser', False) or getattr(request.user, 'role', None) == 'ADMIN'):
        snapshots = snapshots.filter(activity__teacher=request.user)
    snapshot = get_object_or_404(snapshots, id=snapshot_id)
    response = FileResponse(snapshot.image.open('rb'), content_type='image/jpeg')
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@require_GET
@login_required
@teacher_required
def answer_print_data(request, answer_id):
    """Return every submitted answer version for the teacher-side print preview."""
    answer = get_object_or_404(
        Answer.objects.select_related(
            'student', 'student__school', 'question', 'question__activity'
        ),
        id=answer_id,
        question__activity__teacher=request.user,
    )
    activity = answer.question.activity
    revisions = list(answer.submission_revisions.order_by('version', 'id'))
    score_by_revision = dict(
        ActivityStudentScore.objects.filter(answer_revision__in=revisions)
        .values_list('answer_revision_id', 'score')
    )
    if revisions:
        versions = [
            {
                'id': revision.id,
                'version': revision.version,
                'title': writing_version_title(revision.version),
                'submitted_at': timezone.localtime(revision.submitted_at).strftime('%Y-%m-%d %H:%M'),
                'content': submission_snapshot_content(revision.content_snapshot or {}, activity),
                'score': score_by_revision.get(revision.id),
            }
            for revision in revisions
        ]
    else:
        versions = [{
            'id': None,
            'version': 1,
            'title': writing_version_title(1),
            'submitted_at': (
                timezone.localtime(answer.submitted_at).strftime('%Y-%m-%d %H:%M')
                if answer.submitted_at else '-'
            ),
            'content': answer.display_content,
            'score': answer.score,
        }]

    student = answer.student
    return JsonResponse({
        'status': 'success',
        'answer_id': answer.id,
        'school_name': student.school.name if student.school else '',
        'student': {
            'name': student.name,
            'grade': student.grade,
            'class_no': student.class_no,
            'number': student.number,
        },
        'question_content': answer.question.content or activity.question or '',
        'versions': versions,
    })

# [2] 답안 상세 페이지
@login_required
@teacher_required
def answer_detail(request, answer_id):
    answer = get_object_or_404(
        Answer.objects.select_related(
            'student',
            'student__school',
            'question',
            'question__activity',
        ),
        id=answer_id,
        question__activity__teacher=request.user,
    )
    feedback_sessions = answer.feedback_sessions.filter(
        created_by=request.user
    ).order_by('-version', '-id')
    answer_revisions = list(answer.submission_revisions.order_by('version', 'id'))
    if not answer_revisions:
        # 마이그레이션 전 레거시 데이터도 화면에서 답안 1로 안전하게 표시합니다.
        legacy_notebook_pages = list(answer.notebook_pages or [])
        legacy_q1 = answer.ans_q1 or ''
        if not legacy_notebook_pages and not any([answer.ans_q1, answer.ans_q2, answer.ans_q3]):
            legacy_q1 = answer.display_content
        answer_revisions = [SimpleNamespace(
            id=None,
            version=1,
            display_title='답안',
            content_snapshot={
                'ans_q1': legacy_q1,
                'ans_q2': answer.ans_q2 or '',
                'ans_q3': answer.ans_q3 or '',
                'notebook_pages': legacy_notebook_pages,
            },
            submitted_at=answer.submitted_at,
        )]
    feedback_logs = list(
        answer.feedback_results.select_related('answer_revision').order_by('created_at', 'id')
    )
    feedback_by_revision = {}
    latest_revision = answer_revisions[-1]
    submitted_content = submission_snapshot_content(
        latest_revision.content_snapshot, answer.question.activity
    )
    unsubmitted_content = (
        answer.display_content
        if latest_revision.id and not submitted_content and answer.display_content.strip()
        else ''
    )
    for feedback in feedback_logs:
        revision_id = feedback.answer_revision_id or latest_revision.id
        feedback_by_revision.setdefault(revision_id, []).append(feedback)

    score_by_revision = dict(
        ActivityStudentScore.objects.filter(answer_revision__answer=answer)
        .values_list('answer_revision_id', 'score')
    )
    legacy_score = ActivityStudentScore.objects.filter(
        activity=answer.question.activity,
        student=answer.student,
        answer_revision__isnull=True,
    ).values_list('score', flat=True).first()
    answer_entries = []
    for revision_index, revision in enumerate(answer_revisions):
        written_pages = [
            page for page in (revision.content_snapshot.get('notebook_pages') or [])
            if str(page or '').strip()
        ]
        answer_entries.append({
            'target': f'answer-{revision.id or "legacy"}',
            'title': writing_version_title(revision.version),
            'revision': revision,
            'notebook_pages': written_pages,
            'feedbacks': feedback_by_revision.get(revision.id, []),
            'is_latest': revision_index == len(answer_revisions) - 1,
            'quick_score': score_by_revision.get(
                revision.id,
                legacy_score if revision_index == len(answer_revisions) - 1 else None,
            ),
            'unsubmitted_content': unsubmitted_content if revision_index == len(answer_revisions) - 1 else '',
        })
    ordered_answer_ids = list(
        Answer.objects.filter(
            question__activity=answer.question.activity,
            question__activity__teacher=request.user,
            submitted_at__isnull=False,
        )
        .order_by('student__grade', 'student__class_no', 'student__number', 'student__name', 'id')
        .values_list('id', flat=True)
    )
    next_answer_id = None
    previous_answer_id = None
    if answer.id in ordered_answer_ids:
        current_index = ordered_answer_ids.index(answer.id)
        if current_index > 0:
            previous_answer_id = ordered_answer_ids[current_index - 1]
        if current_index + 1 < len(ordered_answer_ids):
            next_answer_id = ordered_answer_ids[current_index + 1]
    return render(request, 'activities/answer_detail.html', {
        'answer': answer,
        'activity': answer.question.activity,
        'feedback_logs': feedback_logs,
        'answer_entries': answer_entries,
        'submitted_content': submitted_content,
        'feedback_sessions': feedback_sessions,
        'previous_answer_id': previous_answer_id,
        'next_answer_id': next_answer_id,
        'personas': Persona.objects.filter(
            Q(creator__isnull=True) | Q(creator=request.user)
        ).select_related('creator'),
    })


@require_POST
@login_required
@teacher_required
def update_answer_score(request, answer_id):
    answer = get_object_or_404(
        Answer.objects.select_related('question__activity'),
        id=answer_id,
        question__activity__teacher=request.user,
    )
    try:
        payload = json.loads(request.body or '{}')
        score = parse_quick_score(payload.get('score'))
    except (json.JSONDecodeError, TypeError, ValueError):
        return JsonResponse(
            {'status': 'error', 'message': '점수는 0점부터 5점까지만 선택할 수 있습니다.'},
            status=400,
        )

    revision_id = payload.get('answer_revision_id')
    revision = (
        answer.submission_revisions.filter(id=revision_id).first()
        if revision_id else answer.latest_submission_revision()
    )
    if not revision:
        return JsonResponse(
            {'status': 'error', 'message': '점수를 저장할 제출 답안 버전을 찾을 수 없습니다.'},
            status=404,
        )

    # Answer.score is retained only as a compatibility mirror for the latest version.
    if revision.id == getattr(answer.latest_submission_revision(), 'id', None):
        answer.score = score
        answer.save(update_fields=['score'])
    ActivityStudentScore.objects.update_or_create(
        answer_revision=revision,
        defaults={
            'activity': answer.question.activity,
            'student': answer.student,
            'score': score,
        },
    )
    return JsonResponse({
        'status': 'success', 'score': score, 'label': f'{score}점',
        'answer_revision_id': revision.id,
    })


@require_POST
@login_required
@teacher_required
def update_student_score(request, activity_id, student_id):
    """답안 및 응시 상태를 만들거나 변경하지 않고 대상 학생의 점수를 저장합니다."""
    activity = get_object_or_404(
        Activity,
        id=activity_id,
        teacher=request.user,
    )

    target_students = activity.target_students.all()
    if not target_students.exists():
        target_students = get_accessible_students(request.user)
    student = get_object_or_404(target_students, id=student_id)

    try:
        payload = json.loads(request.body or '{}')
        score = parse_quick_score(payload.get('score'))
    except (json.JSONDecodeError, TypeError, ValueError):
        return JsonResponse(
            {'status': 'error', 'message': '점수는 0점부터 5점까지만 선택할 수 있습니다.'},
            status=400,
        )

    answer = Answer.objects.filter(student=student, question__activity=activity).first()
    requested_revision_id = payload.get('answer_revision_id')
    revision = None
    if answer and requested_revision_id:
        revision = answer.submission_revisions.filter(id=requested_revision_id).first()
        if not revision:
            return JsonResponse(
                {'status': 'error', 'message': '이 학생의 답안 버전을 찾을 수 없습니다.'},
                status=404,
            )
    elif answer:
        revision = answer.latest_submission_revision()
    if revision:
        score_record, created = ActivityStudentScore.objects.update_or_create(
            answer_revision=revision,
            defaults={'activity': activity, 'student': student, 'score': score},
        )
    else:
        score_record, created = ActivityStudentScore.objects.update_or_create(
            activity=activity,
            student=student,
            answer_revision__isnull=True,
            defaults={'score': score},
        )
    if (
        answer is not None and revision
        and revision.id == getattr(answer.latest_submission_revision(), 'id', None)
        and answer.score != score
    ):
        answer.score = score
        answer.save(update_fields=['score'])

    return JsonResponse({
        'status': 'success',
        'score': score,
        'label': f'{score}점',
        'answer_id': answer.id if answer else None,
        'score_id': score_record.id,
        'score_created': created,
        'answer_revision_id': revision.id if revision else None,
        'revision_title': writing_version_title(revision.version) if revision else '',
    })


@require_POST
@login_required
@teacher_required
def save_feedback_result(request, answer_id):
    answer = get_object_or_404(
        Answer.objects.select_related('student', 'question__activity'),
        id=answer_id,
        question__activity__teacher=request.user,
    )
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': '저장 요청 형식이 올바르지 않습니다.'}, status=400)

    feedback_content = str(payload.get('feedback_content') or '').strip()
    task_type = str(payload.get('task_type') or '').strip()
    persona_used = payload.get('persona_used') or {}
    feedback_session_id = payload.get('feedback_session_id')
    is_rewrite_assigned = payload.get('is_rewrite_assigned') is True
    feedback_title = (str(payload.get('feedback_title') or '').strip() or '피드백')[:150]
    options_snapshot = payload.get('options_snapshot')
    if not isinstance(options_snapshot, dict):
        options_snapshot = persona_used
    valid_task_types = {value for value, _ in FeedbackResult.TaskType.choices}
    if not feedback_content:
        return JsonResponse({'status': 'error', 'message': '저장할 결과 내용을 입력해주세요.'}, status=400)
    if task_type not in valid_task_types:
        return JsonResponse({'status': 'error', 'message': '지원하지 않는 작업 유형입니다.'}, status=400)
    if not isinstance(persona_used, dict):
        persona_used = {'summary': str(persona_used)[:500]}
    if not feedback_session_id:
        latest_revision = answer.latest_submission_revision()
        if latest_revision and submission_snapshot_content(
            latest_revision.content_snapshot, answer.question.activity
        ).strip() != answer.display_content.strip():
            return JsonResponse({
                'status': 'error',
                'message': '학생의 현재 임시 저장 답안과 최종 제출 답안이 다릅니다. 학생이 다시 제출한 뒤 피드백을 저장해주세요.',
            }, status=409)

    feedback_session = None
    if feedback_session_id:
        feedback_session = FeedbackSession.objects.select_related('final_result', 'answer_revision').filter(
            id=feedback_session_id,
            answer=answer,
            created_by=request.user,
        ).first()
        if not feedback_session:
            return JsonResponse({'status': 'error', 'message': '저장할 작업 버전을 찾을 수 없습니다.'}, status=404)
        existing_feedback = getattr(feedback_session, 'final_result', None)
        if existing_feedback and not existing_feedback.is_editable:
            return JsonResponse(
                {'status': 'error', 'message': '학생이 이미 피드백을 열람하여 수정할 수 없습니다.'},
                status=403,
            )
        feedback_title = FeedbackSession.make_unique_title(
            answer=answer,
            created_by=request.user,
            title=feedback_title,
            exclude_session_id=feedback_session.id,
        )

    with transaction.atomic():
        if feedback_session:
            feedback = FeedbackResult.objects.select_for_update().filter(
                source_session=feedback_session
            ).first()
            if feedback and not feedback.is_editable:
                return JsonResponse(
                    {'status': 'error', 'message': '학생이 이미 피드백을 열람하여 수정할 수 없습니다.'},
                    status=403,
                )
            if feedback:
                if feedback.is_published:
                    is_rewrite_assigned = feedback.is_rewrite_assigned
                feedback.student = answer.student
                feedback.activity = answer.question.activity
                feedback.answer = answer
                feedback.task_type = task_type
                feedback.feedback_title = feedback_title
                feedback.feedback_content = feedback_content
                feedback.persona_used = persona_used
                feedback.is_rewrite_assigned = is_rewrite_assigned
                feedback.save(update_fields=[
                    'student', 'activity', 'answer', 'task_type', 'feedback_title',
                    'feedback_content', 'persona_used', 'is_rewrite_assigned',
                ])
            else:
                feedback = FeedbackResult.objects.create(
                    source_session=feedback_session,
                    student=answer.student,
                    activity=answer.question.activity,
                    answer=answer,
                    answer_revision=feedback_session.answer_revision,
                    task_type=task_type,
                    feedback_title=feedback_title,
                    feedback_content=feedback_content,
                    persona_used=persona_used,
                    is_rewrite_assigned=is_rewrite_assigned,
                )
            session_updates = {
                'content': feedback_content,
                'options_snapshot': options_snapshot,
                'status': FeedbackSession.Status.FINAL,
                'updated_at': timezone.now(),
            }
            if feedback_title:
                session_updates['feedback_title'] = feedback_title
            FeedbackSession.objects.filter(id=feedback_session.id).update(**session_updates)
        else:
            feedback = FeedbackResult.objects.create(
                student=answer.student,
                activity=answer.question.activity,
                answer=answer,
                answer_revision=answer.submission_revisions.order_by('-version', '-id').first(),
                task_type=task_type,
                feedback_title=feedback_title,
                feedback_content=feedback_content,
                persona_used=persona_used,
                is_rewrite_assigned=is_rewrite_assigned,
            )
    return JsonResponse({
        'status': 'success',
        'feedback_id': feedback.id,
        'type_name': feedback.type_name,
        'feedback_title': feedback.display_title,
        'is_published': feedback.is_published,
        'is_read': feedback.is_read,
        'is_editable': feedback.is_editable,
        'is_rewrite_assigned': feedback.is_rewrite_assigned,
    })


@require_POST
@login_required
@teacher_required
def update_feedback_rewrite_assignment(request, feedback_id):
    """학생 배부 전 피드백의 고쳐쓰기 과제 여부를 변경합니다."""
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': '요청 형식이 올바르지 않습니다.'}, status=400)

    with transaction.atomic():
        feedback = get_object_or_404(
            FeedbackResult.objects.select_for_update().select_related('activity'),
            id=feedback_id,
            activity__teacher=request.user,
        )
        if feedback.is_published:
            return JsonResponse(
                {'status': 'error', 'message': '이미 학생에게 배부된 피드백의 고쳐쓰기 설정은 변경할 수 없습니다.'},
                status=409,
            )
        feedback.is_rewrite_assigned = payload.get('is_rewrite_assigned') is True
        feedback.save(update_fields=['is_rewrite_assigned'])
    return JsonResponse({
        'status': 'success',
        'feedback_id': feedback.id,
        'is_rewrite_assigned': feedback.is_rewrite_assigned,
    })


@require_POST
@login_required
@teacher_required
def publish_feedback_result(request, feedback_id):
    feedback = get_object_or_404(
        FeedbackResult.objects.select_related('activity'),
        id=feedback_id,
        activity__teacher=request.user,
    )
    if not feedback.is_published:
        feedback.is_published = True
        feedback.published_at = timezone.now()
        feedback.save(update_fields=['is_published', 'published_at'])
    return JsonResponse({
        'status': 'success',
        'feedback_id': feedback.id,
        'is_published': True,
        'is_read': feedback.is_read,
        'is_editable': feedback.is_editable,
        'published_at': timezone.localtime(feedback.published_at).strftime('%Y.%m.%d %H:%M'),
        'read_at': (
            timezone.localtime(feedback.read_at).strftime('%Y.%m.%d %H:%M')
            if feedback.read_at else None
        ),
    })


@require_POST
@login_required
@teacher_required
def update_feedback_result(request, feedback_id):
    """포트폴리오 상세 화면에서 학생이 읽기 전 피드백 본문을 수정합니다."""
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': '수정 요청 형식이 올바르지 않습니다.'}, status=400)

    feedback_content = str(payload.get('feedback_content') or '').strip()
    if not feedback_content:
        return JsonResponse({'status': 'error', 'message': '피드백 내용을 입력해주세요.'}, status=400)

    with transaction.atomic():
        feedback = get_object_or_404(
            FeedbackResult.objects.select_for_update().select_related('activity', 'source_session'),
            id=feedback_id,
            activity__teacher=request.user,
        )
        if not feedback.is_editable:
            return JsonResponse(
                {'status': 'error', 'message': '학생이 이미 피드백을 열람하여 수정할 수 없습니다.'},
                status=403,
            )
        feedback.feedback_content = feedback_content
        feedback.save(update_fields=['feedback_content'])
        if feedback.source_session_id:
            FeedbackSession.objects.filter(id=feedback.source_session_id).update(
                content=feedback_content,
                updated_at=timezone.now(),
            )

    return JsonResponse({
        'status': 'success',
        'feedback_id': feedback.id,
        'feedback_content': feedback.feedback_content,
        'is_editable': feedback.is_editable,
    })


def _serialize_feedback_session(session):
    feedback = getattr(session, 'final_result', None)
    return {
        'id': session.id,
        'feedback_title': session.feedback_title,
        'content': session.content,
        'options_snapshot': session.options_snapshot,
        'version': session.version,
        'status': session.status,
        'status_label': session.get_status_display(),
        'created_at': timezone.localtime(session.created_at).strftime('%Y.%m.%d %H:%M'),
        'updated_at': timezone.localtime(session.updated_at).strftime('%Y.%m.%d %H:%M'),
        'feedback_result': ({
            'id': feedback.id,
            'is_published': feedback.is_published,
            'is_read': feedback.is_read,
            'is_editable': feedback.is_editable,
            'is_rewrite_assigned': feedback.is_rewrite_assigned,
            'published_at': (
                timezone.localtime(feedback.published_at).strftime('%Y.%m.%d %H:%M')
                if feedback.published_at else None
            ),
            'read_at': (
                timezone.localtime(feedback.read_at).strftime('%Y.%m.%d %H:%M')
                if feedback.read_at else None
            ),
        } if feedback else None),
    }


@require_GET
@login_required
@teacher_required
def feedback_session_detail(request, answer_id, session_id):
    session = get_object_or_404(
        FeedbackSession.objects.select_related('answer__question__activity', 'final_result'),
        id=session_id,
        answer_id=answer_id,
        answer__question__activity__teacher=request.user,
        created_by=request.user,
    )
    return JsonResponse({'status': 'success', 'session': _serialize_feedback_session(session)})


@require_POST
@login_required
@teacher_required
def save_feedback_session(request, answer_id, session_id):
    session = get_object_or_404(
        FeedbackSession.objects.select_related('answer__question__activity', 'final_result'),
        id=session_id,
        answer_id=answer_id,
        answer__question__activity__teacher=request.user,
        created_by=request.user,
    )
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': '저장 요청 형식이 올바르지 않습니다.'}, status=400)

    title = (str(payload.get('feedback_title') or '').strip() or '피드백')[:150]
    content = str(payload.get('content') or '')
    options_snapshot = payload.get('options_snapshot')
    if options_snapshot is not None and not isinstance(options_snapshot, dict):
        return JsonResponse({'status': 'error', 'message': '생성 옵션 형식이 올바르지 않습니다.'}, status=400)
    with transaction.atomic():
        final_result = FeedbackResult.objects.select_for_update().filter(source_session=session).first()
        if final_result and not final_result.is_editable:
            return JsonResponse(
                {'status': 'error', 'message': '학생이 이미 피드백을 열람하여 수정할 수 없습니다.'},
                status=403,
            )

        title = FeedbackSession.make_unique_title(
            answer=session.answer,
            created_by=request.user,
            title=title,
            exclude_session_id=session.id,
        )

        session.feedback_title = title
        session.content = content
        session.status = FeedbackSession.Status.DRAFT
        update_fields = ['feedback_title', 'content', 'status', 'updated_at']
        if options_snapshot is not None:
            session.options_snapshot = options_snapshot
            update_fields.append('options_snapshot')
        session.save(update_fields=update_fields)
    return JsonResponse({'status': 'success', 'session': _serialize_feedback_session(session)})

# [3] 답안 삭제(폐기) 처리
@login_required
@teacher_required
def answer_delete(request, answer_id):
    answer = get_object_or_404(Answer, id=answer_id)
    activity = answer.question.activity
    activity_id = activity.id
    
    # 답안 삭제
    answer.delete()
    
    messages.success(request, "답안을 삭제(반려)했습니다.")
    
    # 1. Query Parameter (현재 파라미터 보존)
    # category, sub, class_id, target(학급 필터), q(검색어) 등 모든 필수 상태값 추출
    params = {}
    for key in ['category', 'sub', 'class_id', 'q']:
        val = request.GET.get(key)
        if val:
            params[key] = val
            
    # target은 multi-value 파라미터이므로 getlist로 별도 처리
    targets = request.GET.getlist('target')
    if targets:
        params['target'] = targets
        
    if params:
        # urlencode에 doseq=True를 주어 리스트 타입인 target이 올바르게 인코딩되도록 합니다.
        query_string = urlencode(params, doseq=True)
        base_url = reverse('activity_result', kwargs={'activity_id': activity_id})
        return redirect(f'{base_url}?{query_string}')
        
    # 2. Referer (이전 페이지)
    referer = request.META.get('HTTP_REFERER')
    if referer:
        return redirect(referer)
        
    # 3. 대시보드 메인
    return redirect('dashboard')

# [4] 선생님 특이사항 메모 저장 (AJAX)
@login_required
@teacher_required
def save_note(request, activity_id, student_id):
    if request.method == 'POST':
        try:
            activity = get_object_or_404(Activity, id=activity_id, teacher=request.user)
            student = get_object_or_404(get_accessible_students(request.user), id=student_id)
            
            # Answer 객체 조회 또는 생성 (메모 저장을 위해)
            from ..models import Question
            question = activity.questions.first()
            if not question:
                # Question이 없으면 생성 (생성 시점에 이미 생성되어 있어야 함)
                question = Question.objects.create(
                    activity=activity,
                    content=activity.question,
                    conditions=activity.conditions
                )

            answer, created = Answer.objects.get_or_create(
                student=student,
                question=question,
                defaults={'content': ''} # 빈 답안으로 생성
            )
            
            note_content = request.POST.get('note', '')
            answer.note = note_content
            answer.save()
            
            return JsonResponse({
                'status': 'success', 
                'message': '메모가 저장되었습니다.',
                'answer_id': answer.id
            })
        except Exception as e:
            return JsonResponse({'status': 'error', 'message': str(e)}, status=400)
    return JsonResponse({'status': 'fail'}, status=405)
'''
@login_required
@teacher_required
def save_note(request, answer_id):
    if request.method == 'POST':
        answer = get_object_or_404(Answer, id=answer_id)
        answer.note = request.POST.get('note', '')
        answer.save()
        messages.success(request, "특이사항 저장 완료.")
        return redirect('activity_result', activity_id=answer.question.activity.id)
    return redirect('dashboard')
'''
