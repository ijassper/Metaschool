import json
from io import BytesIO

from PIL import Image, ImageOps
from pathlib import Path

from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import BigIntegerField, Count, Exists, F, Min, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from accounts.decorators import teacher_required
from accounts.models import Student
from ..models import Activity, ActivityChatRoom, ActivityChatMessage, StudentChatRead
from .main_views import get_accessible_students


def chat_settings(activity):
    rooms = activity.chat_rooms.filter(archived=False).order_by('pk').prefetch_related('members')
    if not rooms:
        return {}
    return {
        'mode': rooms[0].mode, 'files': rooms[0].allow_files, 'limit': rooms[0].student_message_limit,
        'members': {str(s.pk): room.group_number
                    for room in rooms for s in room.members.all()},
    }


def parse_chat(post, teacher):
    if 'chat_settings' not in post:
        return None
    try:
        data = json.loads(post['chat_settings'])
        if data == {}:
            return []
        mode = data['mode']
        assignments = data['members']
        if mode not in ('direct', 'group') or not isinstance(assignments, dict) or not assignments:
            raise ValueError
        targets = json.loads(post.get('selected_students_json') or '[]') or post.getlist('target_students')
        if (not isinstance(targets, list) or not set(assignments).issubset(map(str, targets))
                or any(not key.isascii() or not key.isdigit() or len(key) > 18 for key in assignments)):
            raise ValueError
        students = get_accessible_students(teacher).filter(pk__in=assignments.keys())
        if len(students) != len(assignments):
            raise ValueError
        groups = {}
        for student in students:
            number = assignments[str(student.pk)]
            if mode == 'group' and (type(number) is not int or not 1 <= number <= len(assignments)):
                raise ValueError
            label = (f'{student.grade}학년 {student.class_no}반 {student.number}번 {student.name}'
                     if mode == 'direct' else f'{number}모둠')
            key = student.pk if mode == 'direct' else number
            groups.setdefault(key, (mode, label, data.get('files') is True, []))[3].append(student.pk)
        if mode == 'group' and sorted(groups) != list(range(1, len(groups) + 1)):
            raise ValueError
    except (ValueError, TypeError, KeyError, OverflowError):
        raise ValueError('채팅 학생과 모둠을 확인해 주세요. 채팅 학생은 평가 대상에 포함되어야 합니다.') from None
    limit = data.get('limit')
    if limit is not None and (type(limit) is not int or not 1 <= limit <= 999):
        raise ValueError('학생 채팅 제한은 1~999 사이의 정수로 입력해 주세요.')
    return [(*groups[key], limit) for key in sorted(groups)]


def save_chat(activity, plan):
    if plan is None:
        return
    existing = activity.chat_rooms.filter(archived=False).prefetch_related('members')
    # 구성원이 바뀌면 이전 대화를 새 구성원에게 노출하지 않는다.
    by_members = {(r.mode, frozenset(s.pk for s in r.members.all())): r for r in existing}
    for index, (mode, label, files, ids, limit) in enumerate(plan, 1):
        number = index if mode == 'group' else 1
        room = by_members.pop((mode, frozenset(ids)), None)
        if room:
            room.label, room.allow_files, room.group_number = label, files, number
            room.student_message_limit = limit
            room.save(update_fields=['label', 'allow_files', 'group_number', 'student_message_limit'])
        else:
            room = activity.chat_rooms.create(
                mode=mode, label=label, allow_files=files, group_number=number, student_message_limit=limit,
            )
            room.members.set(ids)
    activity.chat_rooms.filter(pk__in=[r.pk for r in by_members.values()]).update(archived=True)


def student_room(activity, student):
    if not student:
        return None
    return activity.chat_rooms.filter(archived=False, members=student).first()


def unread_students(teacher):
    return ActivityChatMessage.objects.filter(
        room__activity__teacher=teacher, pk__gt=F('room__teacher_read_id')
    ).exclude(author_id=teacher.pk).order_by()


@login_required
@teacher_required
@never_cache
@require_http_methods(['GET'])
def chat_unread(request):
    messages = unread_students(request.user)
    if 'activity' in request.GET:
        try:
            messages = messages.filter(room__activity_id=int(request.GET['activity']))
        except (ValueError, OverflowError):
            return JsonResponse({}, status=400)
        if request.GET.get('queue') == '1':
            activity = get_object_or_404(Activity, pk=request.GET['activity'], teacher=request.user)
            return JsonResponse({'rooms': [
                {'id': room.pk, 'opened': room.opened, 'count': room.waiting}
                for room in teacher_rooms(activity)
            ]})
        key = 'room_id'
    else:
        messages = messages.filter(room__activity__category=request.GET.get('category', 'ESSAY'))
        if request.GET.get('sub'):
            messages = messages.filter(room__activity__sub_category=request.GET['sub'])
        key = 'room__activity_id'
    return JsonResponse(dict(messages.values_list(key).annotate(total=Count('pk'))))


@login_required
@never_cache
@require_http_methods(['GET'])
def student_unread(request, room_id):
    if request.user.role != 'STUDENT':
        raise Http404
    room, _ = authorized_room(request, room_id)
    last = StudentChatRead.objects.filter(room=room, user=request.user).values('last_read_id')
    count = room.messages.filter(pk__gt=Coalesce(
        Subquery(last[:1]), 0, output_field=BigIntegerField()
    )).exclude(author=request.user).count()
    return JsonResponse({'count': count})


@login_required
@require_http_methods(['POST'])
def chat_read(request, room_id, message_id):
    room, _ = authorized_room(request, room_id)
    if message_id == 0:
        # Opening an empty room must not acknowledge any messages.
        if request.user.role == 'STUDENT':
            ActivityChatRoom.objects.filter(pk=room.pk, student_opened_at=None).update(
                student_opened_at=timezone.now())
        else:
            ActivityChatRoom.objects.filter(pk=room.pk).update(teacher_visited_at=timezone.now())
        return HttpResponse(status=204)
    if not room.messages.filter(pk=message_id).exists():
        raise Http404
    if request.user.role == 'STUDENT':
        receipt, created = StudentChatRead.objects.get_or_create(
            room=room, user=request.user, defaults={'last_read_id': message_id})
        if not created:
            StudentChatRead.objects.filter(pk=receipt.pk, last_read_id__lt=message_id).update(
                last_read_id=message_id)
        return HttpResponse(status=204)
    ActivityChatRoom.objects.filter(pk=room.pk, teacher_read_id__lt=message_id).update(
        teacher_read_id=message_id, teacher_visited_at=timezone.now())
    return HttpResponse(status=204)


def teacher_rooms(activity):
    student = ~Q(messages__author_id=activity.teacher_id)
    pending = student & Q(messages__pk__gt=F('teacher_read_id'))
    rooms = list(activity.chat_rooms.annotate(
        has_receipt=Exists(StudentChatRead.objects.filter(room_id=OuterRef('pk'))),
        first_message=Min('messages__pk', filter=student),
        first_pending=Min('messages__pk', filter=pending),
        waiting=Count('messages', filter=pending),
    ).prefetch_related('members'))

    def priority(room):
        room.opened = bool(room.student_opened_at or room.has_receipt or room.first_message)
        member = next(iter(room.members.all()), None)
        number = ((member.grade, member.class_no, member.number) if room.mode == 'direct' and member
                  else (0, 0, room.group_number))
        if room.first_pending:
            rank = (0, room.first_pending)
        elif not room.opened:
            rank = (3, number)
        elif room.teacher_visited_at:
            rank = (2, room.teacher_visited_at)
        else:
            rank = (1, number)
        return room.archived, rank, room.pk

    return sorted(rooms, key=priority)


@login_required
@teacher_required
@never_cache
def chat_history(request, activity_id):
    activity = get_object_or_404(Activity, pk=activity_id, teacher=request.user)
    rooms = teacher_rooms(activity)
    return render(request, 'activities/chat_history.html', {
        'activity': activity, 'rooms': rooms,
        'layout': 'activities/_chat_popup.html' if request.GET.get('popup') else 'base.html',
    })


def manually_open_for_chat(activity):
    return activity.is_force_open and activity.allow_edit_after_submission and not activity.is_paused


def authorized_room(request, room_id, writing=False):
    rooms = ActivityChatRoom.objects.select_related('activity')
    if writing:
        rooms = rooms.select_for_update()
    room = get_object_or_404(rooms, pk=room_id)
    activity = room.activity
    user = request.user
    if activity.teacher_id == user.pk and user.is_approved and user.role != 'STUDENT':
        return room, '선생님'
    if user.role != 'STUDENT' or room.archived or not user.email:
        raise Http404
    candidates = Student.objects.filter(email=user.email)
    first_id = candidates.order_by(*(Student._meta.ordering or ['pk'])).values('pk')[:1]
    student = room.members.filter(pk=Subquery(first_id), activities=activity).only(
        'name', 'class_no', 'number').first()
    if not student:
        raise Http404
    if activity.start_time and timezone.now() < activity.start_time and not manually_open_for_chat(activity):
        raise Http404
    return room, f'{student.class_no}반 {student.number}번 {student.name}'


def closed_reason(room):
    activity = room.activity
    now = timezone.now()
    if room.archived:
        return '보관된 채팅방입니다.'
    if activity.is_paused:
        return '교사가 활동을 일시 중지했습니다. 대화만 볼 수 있습니다.'
    if manually_open_for_chat(activity):
        return ''
    if activity.deadline and now >= activity.deadline:
        return '제출 기한이 지나 대화만 볼 수 있습니다.'
    if ((activity.start_time and now < activity.start_time)
            or (not activity.is_schedule_controlled and not activity.is_active and not activity.is_force_open)):
        return '응시 기간 중에만 채팅할 수 있습니다.'
    return ''


def remaining_messages(room, user):
    if room.student_message_limit is None or user.role != 'STUDENT':
        return None
    sent = room.messages.filter(author_id=user.pk).count()
    return max(0, room.student_message_limit - sent)


def valid_file(upload):
    if not 0 < upload.size <= 2 * 1024 * 1024:
        return False
    signatures = {'.pdf': b'%PDF-', '.png': b'\x89PNG\r\n\x1a\n',
                  '.jpg': b'\xff\xd8\xff', '.jpeg': b'\xff\xd8\xff'}
    signature = signatures.get(Path(upload.name).suffix.lower())
    header = upload.read(8)
    upload.seek(0)
    return signature and header.startswith(signature) and len(upload.name) <= 180


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def chat_messages(request, room_id):
    if request.method == 'POST':
        body = request.POST.get('body', '').strip()
        upload = request.FILES.get('file')
        with transaction.atomic():
            room, author = authorized_room(request, room_id, writing=True)
            reason = closed_reason(room)
            if reason:
                return JsonResponse({'error': reason}, status=403)
            # 방 잠금을 유지한 상태에서 확인해 동시 전송 시에도 제한을 지킨다.
            if remaining_messages(room, request.user) == 0:
                return JsonResponse({'error': '허용된 채팅 횟수를 모두 사용했습니다.'}, status=403)
            if upload and not room.allow_files:
                return JsonResponse({'error': '파일 업로드가 허용되지 않습니다.'}, status=403)
            if upload and not valid_file(upload):
                return JsonResponse({'error': '2MB 이하의 PDF, PNG, JPG 파일만 보낼 수 있습니다.'}, status=400)
            if len(body) > 2000 or (not body and not upload):
                return JsonResponse({'error': '메시지를 1~2,000자로 입력해 주세요.'}, status=400)
            room.messages.create(author=request.user, author_label=author, body=body,
                                 filename=upload.name if upload else '',
                                 attachment=upload.read() if upload else None)
        return JsonResponse({'sent': True})

    room, _ = authorized_room(request, room_id)
    if request.GET.get('download') == 'txt':
        if room.activity.teacher_id != request.user.pk:
            raise Http404
        response = HttpResponse(content_type='text/plain; charset=utf-8')
        response['Content-Disposition'] = content_disposition_header(True, f'채팅기록-{room.pk}.txt')
        response.write(f'\ufeff{room.activity.title} · {room.label}\n\n')
        for message in room.messages.defer('attachment').order_by('pk').iterator():
            stamp = timezone.localtime(message.created_at).strftime('%Y-%m-%d %H:%M:%S')
            response.write(f'[{stamp}] {message.author_label}\n{message.body}\n')
            if message.filename:
                response.write(f'첨부 파일 · {message.filename}\n')
            response.write('\n')
        return response
    cursor = request.GET.get('after', '0')
    if not cursor.isascii() or not cursor.isdigit() or len(cursor) > 18:
        return JsonResponse({'error': '잘못된 메시지 번호입니다.'}, status=400)
    rows = list(room.messages.defer('attachment').filter(pk__gt=cursor).order_by('pk')[:101])
    return JsonResponse({
        'remaining': remaining_messages(room, request.user),
        'closed': closed_reason(room), 'files': room.allow_files, 'more': len(rows) > 100,
        'messages': [{
            'id': m.pk, 'name': m.author_label, 'mine': m.author_id == request.user.pk,
            'body': m.body, 'time': timezone.localtime(m.created_at).strftime('%Y.%m.%d %H:%M'),
            'filename': m.filename,
            'url': reverse('chat_attachment', args=[room.pk, m.pk]) if m.filename else '',
        } for m in rows[:100]],
    })


@login_required
@never_cache
def chat_attachment(request, room_id, message_id):
    room, _ = authorized_room(request, room_id)
    message = get_object_or_404(room.messages, pk=message_id, attachment__isnull=False)
    if request.GET.get('thumbnail') == '1':
        try:
            with Image.open(BytesIO(message.attachment), formats=['PNG', 'JPEG']) as image:
                if image.width * image.height > 20000000:
                    raise Http404
                image.thumbnail((400, 320))
                thumb = ImageOps.exif_transpose(image).convert('RGB')
                thumb.info.clear()
                response = HttpResponse(content_type='image/jpeg')
                thumb.save(response, 'JPEG', quality=83)
        except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
            raise Http404
        response['X-Content-Type-Options'] = 'nosniff'
        return response
    response = HttpResponse(bytes(message.attachment), content_type='application/octet-stream')
    response['Content-Disposition'] = content_disposition_header(True, message.filename)
    response['X-Content-Type-Options'] = 'nosniff'
    return response
