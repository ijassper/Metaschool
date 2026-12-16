import hashlib
import json
import io
import re
import requests
from functools import wraps
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

from PIL import Image, ImageOps, UnidentifiedImageError
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.files.base import ContentFile
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, F, Max, Min, Q
from django.db.models.functions import Coalesce, TruncDate
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_http_methods, require_POST

from accounts.decorators import teacher_required
from accounts.models import Student
from ..models import (
    CourseNotebook, CourseNotebookAssessment, CourseNotebookExemplar, CourseNotebookMaterial, CourseNotebookPage,
    CourseNotebookSection, CourseNotebookStickyNote,
)
from ..course_notebook_processing import (
    _config_value, _google_vision_ocr, accept_native_document_scan,
    ensure_archive_image, process_course_notebook_page,
)
from ..course_notebook_local_ocr import recognize_notebook_image
from ..course_notebook_ai_ocr import MODELS, compare_notebook_image
from ..course_notebook_exemplar import generate_course_notebook_exemplar, grade_course_notebook
from .main_views import get_accessible_student_ids, get_student_tree


MATERIAL_EXTENSIONS = {'.pdf', '.jpg', '.jpeg', '.png', '.doc', '.docx'}
MATERIAL_MAX_SIZE = 25 * 1024 * 1024


def _parse_notebook_date(value):
    if isinstance(value, datetime):
        return timezone.localtime(value).date() if timezone.is_aware(value) else value.date()
    if isinstance(value, date):
        return value
    if not value:
        return None
    try:
        return parse_date(value)
    except (TypeError, ValueError):
        return None
PHOTO_ROTATIONS = {'0': 0, '90': 90, '180': 180, '270': 270}
SUPPORTED_NOTEBOOK_IMAGE_FORMATS = {'JPEG', 'PNG', 'WEBP'}


def _validate_notebook_image(source):
    """Decode the entire upload before a database row or file is created."""
    try:
        source.seek(0)
        with Image.open(source) as image:
            if image.format not in SUPPORTED_NOTEBOOK_IMAGE_FORMATS:
                raise ValueError('unsupported image format')
            if image.width * image.height > 60_000_000:
                raise ValueError('image dimensions are too large')
            image.load()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise ValueError('사진을 읽을 수 없습니다. JPG, PNG 또는 WebP 사진을 다시 촬영하거나 변환해 올려 주세요.') from exc
    finally:
        source.seek(0)


def _rotated_notebook_image(source, degrees):
    """Save the selected direction in the image bytes, not just the browser preview."""
    with Image.open(source) as opened:
        image = ImageOps.exif_transpose(opened).convert('RGB')
        image = image.rotate(-degrees, expand=True)
        output = io.BytesIO()
        image.save(output, format='JPEG', quality=90, optimize=True)
    return ContentFile(output.getvalue(), name=f'{Path(source.name).stem}-rotated.jpg')


def _redirect_missing_student_notebook(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        try:
            return view(request, *args, **kwargs)
        except Http404:
            if getattr(request.user, 'role', None) != 'STUDENT':
                raise
            # An existing resource owned by another student must still return 404.
            if 'page_id' in kwargs and CourseNotebookPage.objects.filter(id=kwargs['page_id']).exists():
                raise
            if 'notebook_id' in kwargs and CourseNotebook.objects.filter(id=kwargs['notebook_id']).exists():
                raise
            if request.headers.get('Accept') == 'application/json' or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({'message': '삭제되었거나 접근할 수 없는 노트입니다.', 'redirect_url': reverse('dashboard')}, status=410)
            messages.info(request, '삭제되었거나 접근할 수 없는 노트입니다. 대시보드로 이동합니다.')
            return redirect('dashboard')
    return wrapped


def parse_section_outline(raw_outline):
    """Turn headings, bullets, or two-space indentation into a bounded section tree."""
    parsed = []
    previous_depth = 0
    for line_number, raw_line in enumerate((raw_outline or '').splitlines(), start=1):
        if not raw_line.strip():
            continue
        leading_spaces = len(raw_line.expandtabs(2)) - len(raw_line.expandtabs(2).lstrip(' '))
        stripped = raw_line.strip()
        heading = re.match(r'^(#{1,7})\s+(.+)$', stripped)
        if heading:
            requested_depth = len(heading.group(1)) - 1
            title = heading.group(2).strip()
        else:
            title = re.sub(r'^(?:[-*+]\s+|\d+[.)]\s+)', '', stripped).strip()
            requested_depth = leading_spaces // 2
        if not title:
            continue
        if len(title) > 100:
            raise ValueError(f'{line_number}번째 단원명은 100자 이내로 입력해 주세요.')
        depth = min(requested_depth, previous_depth + 1) if parsed else 0
        depth = min(depth, 6)
        parsed.append({'title': title, 'depth': depth})
        previous_depth = depth
        if len(parsed) > 100:
            raise ValueError('단원은 최대 100개까지 만들 수 있습니다.')
    return parsed


def create_sections(notebook, parsed_sections):
    parents = {}
    for position, item in enumerate(parsed_sections):
        depth = item['depth']
        section = CourseNotebookSection.objects.create(
            notebook=notebook,
            parent=parents.get(depth - 1) if depth else None,
            title=item['title'],
            depth=depth,
            position=position,
        )
        parents[depth] = section
        for stale_depth in [value for value in parents if value > depth]:
            del parents[stale_depth]


def sync_sections(notebook, parsed_sections):
    """Update the outline in place so existing page-to-section links survive when possible."""
    existing = list(notebook.sections.order_by('position', 'id'))
    active_sections = []
    parents = {}
    for position, item in enumerate(parsed_sections):
        depth = item['depth']
        parent = parents.get(depth - 1) if depth else None
        if position < len(existing):
            section = existing[position]
            section.title = item['title']
            section.depth = depth
            section.position = position
            section.parent = parent
            section.save(update_fields=['title', 'depth', 'position', 'parent'])
        else:
            section = CourseNotebookSection.objects.create(
                notebook=notebook,
                parent=parent,
                title=item['title'],
                depth=depth,
                position=position,
            )
        active_sections.append(section)
        parents[depth] = section
        for stale_depth in [value for value in parents if value > depth]:
            del parents[stale_depth]
    if len(existing) > len(active_sections):
        notebook.sections.filter(id__in=[section.id for section in existing[len(active_sections):]]).delete()


def serialize_section_outline(notebook):
    return '\n'.join(
        f"{'#' * (min(section.depth, 6) + 1)} {section.title}"
        for section in notebook.sections.order_by('position', 'id')
    )


def validate_material(uploaded):
    extension = Path(uploaded.name).suffix.lower()
    if extension not in MATERIAL_EXTENSIONS:
        return f'{uploaded.name}: PDF, JPG, PNG, DOC, DOCX 파일만 첨부할 수 있습니다.'
    if uploaded.size > MATERIAL_MAX_SIZE:
        return f'{uploaded.name}: 파일 크기는 25MB 이하여야 합니다.'
    return None


def read_notebook_submission(request, current_year):
    values = {
        'title': request.POST.get('title', '').strip(),
        'subject': request.POST.get('subject', '').strip(),
        'description': request.POST.get('description', '').strip(),
        'semester': request.POST.get('semester', ''),
        'cover_color': request.POST.get('cover_color', ''),
        'section_outline': request.POST.get('section_outline', ''),
    }
    materials = request.FILES.getlist('materials')
    try:
        values['academic_year'] = int(request.POST.get('academic_year', current_year))
    except (TypeError, ValueError):
        values['academic_year'] = 0
    errors = []
    if not values['title']:
        errors.append('노트 제목을 입력해 주세요.')
    if not values['subject']:
        errors.append('과목명을 입력해 주세요.')
    if not 2020 <= values['academic_year'] <= current_year + 1:
        errors.append('학년도를 올바르게 입력해 주세요.')
    if values['semester'] not in {value for value, _ in CourseNotebook.Semester.choices}:
        errors.append('학기를 선택해 주세요.')
    if values['cover_color'] not in {value for value, _ in CourseNotebook.COVER_COLOR_CHOICES}:
        errors.append('표지 색상을 선택해 주세요.')
    if len(values['title']) > 30:
        errors.append('노트 제목은 30자 이내로 입력해 주세요.')
    if len(values['subject']) > 60 or len(values['description']) > 1000:
        errors.append('입력 가능한 글자 수를 확인해 주세요.')
    try:
        parsed_sections = parse_section_outline(values['section_outline'])
    except ValueError as error:
        parsed_sections = []
        errors.append(str(error))
    for uploaded in materials:
        material_error = validate_material(uploaded)
        if material_error:
            errors.append(material_error)
    return values, parsed_sections, materials, errors


def notebook_form_context(request, current_year, *, notebook=None, form_values=None):
    if form_values is None:
        if notebook:
            form_values = {
                'academic_year': notebook.academic_year,
                'semester': notebook.semester,
                'subject': notebook.subject,
                'title': notebook.title,
                'description': notebook.description,
                'cover_color': notebook.cover_color,
                'section_outline': serialize_section_outline(notebook),
            }
        else:
            form_values = {
                'academic_year': current_year,
                'semester': CourseNotebook.Semester.YEAR,
                'subject': '',
                'title': '',
                'description': '',
                'cover_color': 'PURPLE',
                'section_outline': '',
            }
    selected_ids = (
        request.POST.getlist('target_students')
        if request.method == 'POST'
        else list(notebook.target_students.values_list('id', flat=True)) if notebook else []
    )
    return {
        'current_year': current_year,
        'student_tree': get_student_tree(request.user),
        'semester_choices': CourseNotebook.Semester.choices,
        'cover_choices': CourseNotebook.COVER_COLOR_CHOICES,
        'selected_students': {str(value) for value in selected_ids},
        'form_values': form_values,
        'notebook': notebook,
        'is_edit': notebook is not None,
        'existing_materials': notebook.materials.all() if notebook else [],
    }


@login_required
@teacher_required
def course_notebook_list(request):
    notebooks = list(CourseNotebook.objects.filter(
        teacher=request.user
    ).prefetch_related('target_students'))
    target_ids_by_notebook = {
        notebook.id: {student.id for student in notebook.target_students.all()}
        for notebook in notebooks
    }
    submitted_ids_by_notebook = {notebook.id: set() for notebook in notebooks}
    submission_pairs = CourseNotebookPage.objects.filter(
        notebook_id__in=target_ids_by_notebook,
    ).values_list('notebook_id', 'student_id').distinct()
    for notebook_id, student_id in submission_pairs:
        if student_id in target_ids_by_notebook.get(notebook_id, set()):
            submitted_ids_by_notebook[notebook_id].add(student_id)
    for notebook in notebooks:
        notebook.submitted_student_count = len(submitted_ids_by_notebook[notebook.id])
    return render(request, 'activities/course_notebook_list.html', {'notebooks': notebooks})


def _period_notebook_inspection(request, today):
    mode = request.POST.get('mode')
    note_date = today
    pages = CourseNotebookPage.objects.filter(
        notebook__teacher=request.user,
        notebook__target_students__id=F('student_id'),
    )
    if mode == 'student':
        student_ids = request.POST.getlist('students')
        if not student_ids or any(not value.isascii() or not value.isdigit() for value in student_ids):
            return JsonResponse({'message': '검사할 학생을 선택해 주세요.'}, status=400)
        pages = pages.filter(student_id__in=student_ids)
    elif mode == 'subject':
        subject = request.POST.get('subject')
        if not subject:
            return JsonResponse({'message': '검사할 과목을 선택해 주세요.'}, status=400)
        pages = pages.filter(notebook__subject=subject)
    elif mode == 'date':
        note_date = _parse_notebook_date(request.POST.get('date'))
        if not note_date or note_date > today:
            return JsonResponse({'message': '오늘 또는 이전 날짜를 선택해 주세요.'}, status=400)
    else:
        return JsonResponse({'message': '검사 방식을 선택해 주세요.'}, status=400)

    pages = pages.annotate(
        effective_note_date=Coalesce('note_date', TruncDate('created_at')),
    ).filter(effective_note_date=note_date)
    return _inspect_period_pages(request, pages)


def _saved_inspection_text(page):
    return page.ocr_corrected_text or (
        page.ocr_raw_text if page.ocr_status in {
            CourseNotebookPage.OcrStatus.COMPLETED, CourseNotebookPage.OcrStatus.NEEDS_REVIEW,
            CourseNotebookPage.OcrStatus.REVIEWED,
        } else ''
    )


def _inspection_student_label(student):
    return f'{student.grade}학년 {student.class_no}반 {student.number}번 {student.name}'


def _inspect_period_pages(request, pages, exemplar=None, students=None):
    page_id = request.POST.get('page_id')
    if not page_id:
        ordered_pages = pages.select_related('student', 'notebook').order_by(
            'student__grade', 'student__class_no', 'student__number', 'notebook__subject', 'id',
        )
        payload = {'pages': [
            {
                'id': page.id,
                'student_id': page.student_id,
                'student': _inspection_student_label(page.student),
                'subject': page.notebook.subject,
                'title': page.memo or '제목 없는 노트',
                'date': page.effective_note_date.strftime('%Y.%m.%d'),
                'detail': reverse('course_notebook_teacher_page', args=[page.notebook_id, page.student_id, page.id]),
                'image': (page.processed_image or page.image).url if page.processed_image or page.image else '',
                'text': _saved_inspection_text(page),
                'ocr_failed': page.ocr_status == CourseNotebookPage.OcrStatus.FAILED,
            }
            for page in ordered_pages
        ], 'has_exemplar': exemplar is not None}
        if students is not None:
            payload['students'] = [
                {'id': student.id, 'label': _inspection_student_label(student)}
                for student in students.order_by('grade', 'class_no', 'number', 'name', 'id')
            ]
        if exemplar is not None:
            payload['assessments'] = [
                _assessment_data(assessment, exemplar.revision)
                for assessment in exemplar.assessments.filter(student_id__in=students.order_by().values('id'))
            ]
        return JsonResponse(payload)
    if not page_id.isascii() or not page_id.isdigit():
        return JsonResponse({'message': '노트 번호가 올바르지 않습니다.'}, status=400)
    with transaction.atomic():
        page = get_object_or_404(pages.select_for_update(), pk=page_id)
        existing_text = _saved_inspection_text(page)
        if existing_text:
            return JsonResponse({'text': existing_text})
        if not _config_value('GOOGLE_VISION_API_KEY'):
            return JsonResponse({'message': '시스템 설정 센터에 Google Vision API 키를 등록해 주세요.'}, status=422)
        if (page.ocr_status == CourseNotebookPage.OcrStatus.PROCESSING
                and page.ocr_processed_at
                and page.ocr_processed_at > timezone.now() - timedelta(minutes=5)):
            return JsonResponse({'message': '이미 변환 중입니다.'}, status=409)
        page.ocr_status = CourseNotebookPage.OcrStatus.PROCESSING
        page.ocr_processed_at = timezone.now()
        page.save(update_fields=['ocr_status', 'ocr_processed_at'])
    try:
        page = process_course_notebook_page(page, vision_only=True)
    except (OSError, ValueError):
        CourseNotebookPage.objects.filter(pk=page.pk).update(ocr_status=CourseNotebookPage.OcrStatus.FAILED)
        return JsonResponse({'message': '노트 사진을 읽을 수 없습니다.'}, status=422)
    if page.ocr_status == CourseNotebookPage.OcrStatus.FAILED:
        http_error = re.fullmatch(r'Google Cloud Vision API가 HTTP (\d{3})를 반환했습니다\.', page.ocr_error)
        if http_error:
            return JsonResponse({'message': http_error[0]}, status=422)
        return JsonResponse({'message': 'Google Cloud Vision 변환에 실패했습니다. 사진 또는 API 설정을 확인해 주세요.'}, status=422)
    return JsonResponse({'text': page.ocr_corrected_text or page.ocr_raw_text})


def _period_exemplar_scope(request, pages, audience):
    lessons = list(pages.order_by().values_list(
        'effective_note_date', 'notebook__subject',
    ).distinct()[:2])
    if len(lessons) != 1:
        return None
    note_date, subject = lessons[0]
    audience_key = hashlib.sha256(json.dumps(audience).encode()).hexdigest()
    return {
        'teacher': request.user,
        'note_date': note_date,
        'subject': subject,
        'audience_key': audience_key,
    }


def _period_exemplar_response(note, saved=True):
    return JsonResponse({'text': note.text, 'revision': note.revision, 'saved': saved})


def _save_period_exemplar(request, scope):
    text = request.POST.get('text', '').strip()
    revision = request.POST.get('revision', '')
    if not text or len(text) > 100_000 or not re.fullmatch(r'[1-9][0-9]{0,8}', revision):
        return JsonResponse({'message': '저장할 모범 노트 본문과 버전을 확인해 주세요.'}, status=400)
    next_revision = int(revision) + 1
    saved = CourseNotebookExemplar.objects.filter(**scope, revision=revision).update(
        text=text, revision=next_revision, updated_at=timezone.now(),
    )
    if not saved:
        return JsonResponse({'message': '다른 화면에서 수정된 노트입니다. 입력 내용을 복사한 뒤 다시 조회해 주세요.'}, status=409)
    return JsonResponse({'text': text, 'revision': next_revision, 'saved': True})


def _assessment_data(assessment, exemplar_revision):
    return {
        'student_id': assessment.student_id,
        'score': assessment.score_half_points / 2,
        'feedback': assessment.feedback,
        'revision': exemplar_revision,
        'assessment_revision': assessment.revision,
        'distributed': assessment.distributed_result.get('revision') == assessment.revision,
        'stale': assessment.exemplar_revision != exemplar_revision,
    }


def _distribute_period_assessments(request, scope, students):
    try:
        revisions = json.loads(request.POST.get('revisions', ''))
        if not isinstance(revisions, dict) or not revisions or any(
            not re.fullmatch(r'[1-9][0-9]{0,18}', key)
            or type(value) is not int or value < 1
            for key, value in revisions.items()
        ):
            raise ValueError
    except ValueError:
        return JsonResponse({'message': '배부할 검사 결과를 선택해 주세요.'}, status=400)
    with transaction.atomic():
        exemplar = get_object_or_404(CourseNotebookExemplar.objects.select_for_update(), **scope, revision__gt=0)
        assessments = list(exemplar.assessments.filter(
            student_id__in=students.filter(pk__in=revisions).order_by().values('id'),
        ))
        if len(assessments) != len(revisions) or any(
            assessment.revision != revisions[str(assessment.student_id)] for assessment in assessments
        ):
            return JsonResponse({'message': '검사 결과가 변경되었습니다. 다시 조회한 뒤 배부해 주세요.'}, status=409)
        for assessment in assessments:
            assessment.distributed_result = {
                'revision': assessment.revision,
                'score': assessment.score_half_points / 2,
                'feedback': assessment.feedback,
            }
        CourseNotebookAssessment.objects.bulk_update(assessments, ['distributed_result'])
    return JsonResponse({'message': f'{len(assessments)}명에게 피드백을 배부했습니다.'})


def _save_period_assessment(request, scope, students):
    student_id = request.POST.get('student_id', '')
    revision = request.POST.get('assessment_revision', '')
    score = request.POST.get('score', '')
    feedback = request.POST.get('feedback', '').strip()
    if (not re.fullmatch(r'[1-9][0-9]{0,18}', student_id)
            or not re.fullmatch(r'[1-9][0-9]{0,8}', revision)
            or not re.fullmatch(r'(?:10(?:\.0)?|[0-9](?:\.[05])?)', score)
            or not feedback or len(feedback) > 10000):
        return JsonResponse({'message': '점수는 0~10점 사이의 0.5점 단위로, 피드백은 10,000자 이내로 입력해 주세요.'}, status=400)

    with transaction.atomic():
        exemplar = get_object_or_404(CourseNotebookExemplar.objects.select_for_update(), **scope, revision__gt=0)
        assessment = get_object_or_404(
            exemplar.assessments.filter(student_id__in=students.order_by().values('id')), student_id=student_id,
        )
        if assessment.revision != int(revision):
            return JsonResponse({'message': '다른 화면에서 검사 결과가 수정되었습니다. 다시 조회해 주세요.'}, status=409)
        assessment.score_half_points = int(float(score) * 2)
        assessment.feedback = feedback
        assessment.revision += 1
        assessment.save(update_fields=['score_half_points', 'feedback', 'revision', 'updated_at'])
    return JsonResponse(_assessment_data(assessment, exemplar.revision))


def _grade_period_student(request, pages, scope):
    exemplar = CourseNotebookExemplar.objects.filter(**scope, revision__gt=0).first()
    if not exemplar:
        return JsonResponse({'message': '저장된 모범 노트가 필요합니다.'}, status=409)
    revision = request.POST.get('revision')
    if revision and revision != str(exemplar.revision):
        return JsonResponse({'message': '모범 노트가 수정되었습니다. 검사를 다시 시작해 주세요.'}, status=409)
    student_id = request.POST.get('student_id', '')
    if not re.fullmatch(r'[1-9][0-9]{0,18}', student_id):
        return JsonResponse({'message': '검사할 학생을 확인해 주세요.'}, status=400)
    student_id = int(student_id)
    texts = [
        _saved_inspection_text(page).strip()
        for page in pages.filter(student_id=student_id).order_by('created_at', 'id')
    ]
    if not texts:
        return JsonResponse({'message': '조회 조건에 해당하는 학생 노트가 없습니다.'}, status=404)
    if not all(texts):
        return JsonResponse({'message': '이 학생의 모든 노트를 먼저 텍스트로 변환해 주세요.'}, status=409)
    current = exemplar.assessments.filter(student_id=student_id).first()
    baseline = current.revision if current else 0
    requested_revision = request.POST.get('assessment_revision')
    if requested_revision is not None and requested_revision != str(baseline):
        return JsonResponse({'message': '다른 화면에서 검사 결과가 수정되었습니다. 다시 조회해 주세요.'}, status=409)
    api_key = next((key.strip() for key in _config_value('GOOGLE_API_KEY').split(',') if key.strip()), '')
    if not api_key:
        return JsonResponse({'message': '시스템 설정 센터에 Gemini API 키를 등록해 주세요.'}, status=422)
    lesson = {
        '날짜': exemplar.note_date.isoformat(),
        '과목': exemplar.subject,
        '모범 수업노트': exemplar.text,
        '학생 필기': texts,
    }
    try:
        assessment = grade_course_notebook(lesson, api_key)
    except (requests.RequestException, ValueError):
        return JsonResponse({
            'code': 'assessment_ai_failed',
            'message': '노트 평가를 생성하지 못했습니다. 잠시 후 다시 시도해 주세요.',
        }, status=502)
    with transaction.atomic():
        latest_exemplar = CourseNotebookExemplar.objects.select_for_update().get(pk=exemplar.pk)
        if latest_exemplar.revision != exemplar.revision:
            return JsonResponse({'message': '모범 노트가 수정되었습니다. 검사를 다시 시작해 주세요.'}, status=409)
        current = latest_exemplar.assessments.filter(student_id=student_id).first()
        if (current.revision if current else 0) != baseline:
            return JsonResponse({'message': '다른 화면에서 검사 결과가 수정되었습니다. 다시 조회해 주세요.'}, status=409)
        saved, _ = latest_exemplar.assessments.update_or_create(student_id=student_id, defaults={
            'score_half_points': int(assessment['score'] * 2),
            'feedback': assessment['feedback'],
            'exemplar_revision': exemplar.revision,
            'revision': baseline + 1,
        })
    return JsonResponse(_assessment_data(saved, exemplar.revision))


def _generate_period_exemplar(pages, scope):
    saved_note = CourseNotebookExemplar.objects.filter(**scope, revision__gt=0).first()
    if saved_note:
        return _period_exemplar_response(saved_note)

    notes_by_student = {}
    source_page_ids = []
    for page in pages.order_by('student_id', 'created_at', 'id'):
        text = _saved_inspection_text(page).strip()
        if text:
            notes_by_student.setdefault(page.student_id, []).append(text)
            source_page_ids.append(page.pk)
    if not notes_by_student:
        return JsonResponse({'message': '변환에 성공한 노트가 한 장 이상 필요합니다.'}, status=409)

    api_key = next((key.strip() for key in _config_value('GOOGLE_API_KEY').split(',') if key.strip()), '')
    if not api_key:
        return JsonResponse({'message': '시스템 설정 센터에 Gemini API 키를 등록해 주세요.'}, status=422)

    started_at = timezone.now()
    with transaction.atomic():
        note, _ = CourseNotebookExemplar.objects.select_for_update().get_or_create(**scope)
        if note.revision:
            return _period_exemplar_response(note)
        if note.generation_started_at and note.generation_started_at > started_at - timedelta(minutes=3):
            return JsonResponse({'message': '모범 노트를 생성 중입니다. 잠시 후 다시 열어 주세요.'}, status=409)
        note.generation_started_at = started_at
        note.save(update_fields=['generation_started_at'])

    lesson = {
        '날짜': scope['note_date'].isoformat(),
        '과목': scope['subject'],
        '학생별 필기': list(notes_by_student.values()),
    }
    claim = CourseNotebookExemplar.objects.filter(pk=note.pk, generation_started_at=started_at)
    try:
        text = generate_course_notebook_exemplar(lesson, api_key, exemplar_id=note.pk)
    except (requests.RequestException, ValueError):
        claim.update(generation_started_at=None)
        return JsonResponse({'message': '모범 노트를 생성하지 못했습니다. 잠시 후 다시 시도해 주세요.'}, status=502)
    with transaction.atomic():
        saved = claim.update(text=text, revision=1, generation_started_at=None, updated_at=timezone.now())
        if not saved:
            return JsonResponse({'message': '모범 노트 상태가 변경됐습니다. 다시 조회해 주세요.'}, status=409)
        note.source_pages.add(*CourseNotebookPage.objects.filter(pk__in=source_page_ids))
    note.text = text
    note.revision = 1
    return _period_exemplar_response(note, saved=False)


def _notebook_class_options(students, targets):
    classes_by_grade = {}
    class_pairs = students.order_by('grade', 'class_no').values_list('grade', 'class_no').distinct()
    for grade, class_no in class_pairs:
        classes_by_grade.setdefault(grade, []).append(class_no)
    valid_targets = {f'{grade}_{class_no}' for grade, classes in classes_by_grade.items() for class_no in classes}
    selected = list(dict.fromkeys(target for target in targets if target in valid_targets))
    options = [
        {'grade': grade, 'classes': [
            {'number': class_no, 'value': f'{grade}_{class_no}', 'checked': f'{grade}_{class_no}' in selected}
            for class_no in classes
        ]}
        for grade, classes in classes_by_grade.items()
    ]
    return options, selected


def _filter_notebook_classes(students, targets):
    selected = Q()
    for target in targets:
        grade, class_no = map(int, target.split('_'))
        selected |= Q(grade=grade, class_no=class_no)
    return students.filter(selected)


def _period_exemplar_audience(options, targets, grade, class_no, search):
    if not targets:
        return grade, class_no, search
    if len(targets) == 1:
        grade, class_no = targets[0].split('_')
        return grade, class_no, search
    selected = set(targets)
    for item in options:
        if selected == {choice['value'] for choice in item['classes']}:
            return str(item['grade']), '', search
    class_numbers = {target.split('_')[1] for target in targets}
    if len(class_numbers) == 1:
        class_no = class_numbers.pop()
        if selected == {
            choice['value'] for item in options for choice in item['classes']
            if str(choice['number']) == class_no
        }:
            return '', class_no, search
    return '', '', search, sorted(targets)


@login_required
@teacher_required
@require_http_methods(['GET', 'POST'])
def course_notebook_period_review(request):
    """Review every target student's notebooks for a selected note-date range."""
    today = timezone.localdate()
    if request.method == 'POST' and request.POST.get('mode') not in {'period', 'exemplar', 'save_exemplar', 'grade_student', 'save_assessment', 'distribute_assessments'}:
        return _period_notebook_inspection(request, today)
    start_value = request.GET.get('start_date', today.isoformat()).strip()
    end_value = request.GET.get('end_date', today.isoformat()).strip()
    start_date = _parse_notebook_date(start_value)
    end_date = _parse_notebook_date(end_value)
    date_error = ''
    if not start_date or not end_date:
        date_error = '시작일과 종료일을 올바르게 입력해 주세요.'
    elif start_date > end_date:
        date_error = '시작일은 종료일보다 늦을 수 없습니다.'

    notebooks = sorted(CourseNotebook.objects.filter(teacher=request.user),
                       key=lambda notebook: (notebook.subject, notebook.title, notebook.id))
    subjects = sorted({notebook.subject for notebook in notebooks})
    notebook_value = request.GET.get('notebook', '').strip()
    selected_subject = request.GET.get('subject', '').strip()
    if not selected_subject:
        selected_subject = next((note.subject for note in notebooks if str(note.id) == notebook_value), '')
    if selected_subject not in subjects:
        selected_subject = ''
    grade_value = request.GET.get('grade', '').strip()
    class_value = request.GET.get('class_no', '').strip()
    search_query = request.GET.get('q', '').strip()
    students = Student.objects.filter(course_notebooks__teacher=request.user).distinct()
    filter_data, selected_targets = _notebook_class_options(students, request.GET.getlist('target'))
    if selected_targets:
        students = _filter_notebook_classes(students, selected_targets)
        grade_value = class_value = ''
    else:
        if grade_value.isdigit():
            students = students.filter(grade=int(grade_value))
        if class_value.isdigit():
            students = students.filter(class_no=int(class_value))
        if grade_value or class_value:
            for item in filter_data:
                for choice in item['classes']:
                    choice['checked'] = (
                        (not grade_value or str(item['grade']) == grade_value)
                        and (not class_value or str(choice['number']) == class_value)
                    )
    displayed_targets = [
        choice['value'] for item in filter_data for choice in item['classes'] if choice['checked']
    ]
    if selected_subject:
        students = students.filter(course_notebooks__teacher=request.user, course_notebooks__subject=selected_subject)
    for token in search_query.split():
        match = Q(name__icontains=token)
        if token.isdigit():
            match |= Q(number=int(token))
        students = students.filter(match)

    visible_notebooks = [notebook for notebook in notebooks
                         if not selected_subject or notebook.subject == selected_subject]
    searched = request.GET.get('searched') == '1' and 'start_date' in request.GET and 'end_date' in request.GET
    review_pages = CourseNotebookPage.objects.filter(
        notebook__teacher=request.user,
        notebook__target_students__id=F('student_id'),
        student_id__in=students.order_by().values('id'),
        notebook_id__in=[notebook.id for notebook in visible_notebooks],
    ).annotate(effective_note_date=Coalesce('note_date', TruncDate('created_at'))).filter(
        effective_note_date__range=(start_date, end_date),
    )
    if request.method == 'POST':
        if date_error or not searched:
            return JsonResponse({'message': date_error or '조회 후 노트 검사를 시작해 주세요.'}, status=400)
        mode = request.POST.get('mode')
        if mode == 'period' and request.POST.get('page_id'):
            return _inspect_period_pages(request, review_pages)
        audience = _period_exemplar_audience(filter_data, selected_targets, grade_value, class_value, search_query)
        source_page_id = request.POST.get('source_page_id')
        if source_page_id and mode in {'exemplar', 'save_exemplar'}:
            if not re.fullmatch(r'[1-9][0-9]{0,18}', source_page_id):
                return JsonResponse({'message': '노트 사진을 확인해 주세요.'}, status=400)
            review_pages = review_pages.filter(pk=source_page_id)
            if not review_pages.exists():
                return JsonResponse({'message': '조회 범위에 해당하는 노트 사진이 없습니다.'}, status=404)
            audience = ('single_page', source_page_id)
        scope = _period_exemplar_scope(request, review_pages, audience)
        if mode == 'period':
            exemplar = CourseNotebookExemplar.objects.filter(**scope, revision__gt=0).first() if scope else None
            return _inspect_period_pages(request, review_pages, exemplar, students)
        if scope is None:
            return JsonResponse({'message': '제출 노트가 있는 날짜와 과목 한 가지씩을 조회해 주세요.'}, status=400)
        if mode == 'save_assessment':
            return _save_period_assessment(request, scope, students)
        if mode == 'distribute_assessments':
            return _distribute_period_assessments(request, scope, students)
        if mode == 'grade_student':
            return _grade_period_student(request, review_pages, scope)
        if mode == 'save_exemplar':
            return _save_period_exemplar(request, scope)
        return _generate_period_exemplar(review_pages, scope)

    class_keys = list(students.order_by('grade', 'class_no').values_list(
        'grade', 'class_no',
    ).distinct())
    class_page = Paginator(class_keys, 1).get_page(request.GET.get('page'))
    selected_class = class_page.object_list[0] if class_page.object_list else None
    page_students = list(students.filter(
        grade=selected_class[0], class_no=selected_class[1],
    ).order_by('number', 'name', 'id')) if selected_class else []
    total_students = students.count()
    student_ids = [student.id for student in page_students]
    target_notebooks = {student_id: set() for student_id in student_ids}
    if student_ids and visible_notebooks:
        for notebook_id, student_id in CourseNotebook.objects.filter(
            teacher=request.user,
            id__in=[notebook.id for notebook in visible_notebooks],
            target_students__id__in=student_ids,
        ).values_list('id', 'target_students__id'):
            target_notebooks[student_id].add(notebook_id)

    student_groups = []
    page_count = 0
    if not date_error:
        pages_by_student_notebook = {}
        if student_ids:
            pages = review_pages.filter(student_id__in=student_ids).select_related('section').order_by(
                'effective_note_date', 'created_at', 'id',
            )
            for page in pages:
                pages_by_student_notebook.setdefault((page.student_id, page.notebook_id), []).append(page)
                page_count += 1
        for student in page_students:
            items = [
                {'notebook': notebook,
                 'pages': pages_by_student_notebook.get((student.id, notebook.id), [])}
                for notebook in visible_notebooks
                if notebook.id in target_notebooks[student.id]
            ]
            student_groups.append({
                'student': student, 'notebooks': items,
                'page_count': sum(len(item['pages']) for item in items),
            })

    review_params = [('start_date', start_value), ('end_date', end_value)]
    review_params.extend(('target', target) for target in selected_targets)
    for key, value in (('subject', selected_subject), ('grade', grade_value),
                       ('class_no', class_value), ('q', search_query)):
        if value:
            review_params.append((key, value))
    if searched:
        review_params.append(('searched', '1'))
    page_query_prefix = '?' + urlencode(review_params) + '&page='
    current_review_params = [*review_params, ('page', class_page.number)]
    return render(request, 'activities/course_notebook_period_review.html', {
        'notebooks': notebooks,
        'subjects': subjects,
        'selected_subject': selected_subject,
        'inspection_available': searched and not date_error and bool(total_students),
        'filter_data': filter_data,
        'selected_targets': displayed_targets,
        'search_query': search_query,
        'start_value': start_value,
        'end_value': end_value,
        'date_error': date_error,
        'student_groups': student_groups,
        'class_page': class_page,
        'selected_class': selected_class,
        'total_students': total_students,
        'page_query_prefix': page_query_prefix,
        'page_count': page_count,
        'period_detail_query': '?' + urlencode([('from', 'period'), *current_review_params]),
    })


def _section_status_tree(sections, page_counts):
    """Keep the teacher's outline order while summing pages into parent units."""
    nodes = {}
    roots = []
    for section in sections:
        nodes[section.id] = {
            'section': section, 'own_count': page_counts.get(section.id, 0),
            'total_count': 0, 'children': [], 'all_leaf_children': False,
        }
    for section in sections:
        node = nodes[section.id]
        parent = nodes.get(section.parent_id)
        (parent['children'] if parent else roots).append(node)

    def total(node):
        node['total_count'] = node['own_count'] + sum(total(child) for child in node['children'])
        node['all_leaf_children'] = bool(node['children']) and all(
            not child['children'] for child in node['children']
        )
        return node['total_count']

    for root in roots:
        total(root)
    return roots


def _section_subtree_ids(sections, section_id):
    children = {}
    for section in sections:
        children.setdefault(section.parent_id, []).append(section.id)
    result = set()
    pending = [section_id]
    while pending:
        current = pending.pop()
        if current in result:
            continue
        result.add(current)
        pending.extend(children.get(current, []))
    return result


@login_required
@teacher_required
@require_http_methods(['GET'])
def course_notebook_submission_status(request, notebook_id):
    """교사가 대상 학생의 노트 작성 현황을 한 화면에서 확인한다."""
    notebook = get_object_or_404(
        CourseNotebook.objects.prefetch_related('sections'),
        id=notebook_id,
        teacher=request.user,
    )
    sections = list(notebook.sections.all())
    all_students = notebook.target_students.order_by('grade', 'class_no', 'number', 'name', 'id')
    filter_data, selected_targets = _notebook_class_options(all_students, request.GET.getlist('target'))

    grade_filter = request.GET.get('grade', '').strip()
    class_filter = request.GET.get('class_no', '').strip()
    search_query = request.GET.get('q', '').strip()
    view_mode = 'date' if request.GET.get('view') == 'date' else 'student'
    date_filter = request.GET.get('note_date', '').strip()
    if date_filter and _parse_notebook_date(date_filter) is None:
        date_filter = ''

    students = all_students.annotate(
        notebook_page_count=Count(
            'course_notebook_pages',
            filter=Q(course_notebook_pages__notebook_id=notebook.id),
            distinct=True,
        ),
        notebook_last_created_at=Max(
            'course_notebook_pages__created_at',
            filter=Q(course_notebook_pages__notebook_id=notebook.id),
        ),
    )
    if selected_targets:
        students = _filter_notebook_classes(students, selected_targets)
        grade_filter = class_filter = ''
    elif grade_filter.isdigit():
        students = students.filter(grade=int(grade_filter))
    else:
        grade_filter = ''
    if not selected_targets and class_filter.isdigit():
        students = students.filter(class_no=int(class_filter))
    else:
        class_filter = ''
    for token in search_query.split():
        token_filter = Q(name__icontains=token)
        if token.isdigit():
            token_filter |= Q(number=int(token))
        students = students.filter(token_filter)
    filtered_students = list(students)
    student_list = filtered_students if view_mode == 'student' else []
    student_ids = [student.id for student in filtered_students]
    section_count_map = {}
    if view_mode == 'student':
        section_count_map = {
            (item['student_id'], item['section_id']): item['page_count']
            for item in CourseNotebookPage.objects.filter(
                notebook=notebook,
                student_id__in=student_ids,
                section_id__isnull=False,
            ).values('student_id', 'section_id').annotate(page_count=Count('id'))
        }
    student_rows = []
    for student in student_list:
        section_statuses = [
            {
                'section': section,
                'page_count': section_count_map.get((student.id, section.id), 0),
            }
            for section in sections
        ]
        student_rows.append({
            'student': student,
            'page_count': student.notebook_page_count,
            'last_created_at': student.notebook_last_created_at,
            'written_section_count': sum(item['page_count'] > 0 for item in section_statuses),
            'section_statuses': section_statuses,
            'section_tree': _section_status_tree(
                sections, {item['section'].id: item['page_count'] for item in section_statuses},
            ),
        })

    page_summary = CourseNotebookPage.objects.filter(
        notebook=notebook,
        student__in=all_students,
    ).aggregate(
        page_count=Count('id'),
        submitted_student_count=Count('student_id', distinct=True),
    )
    total_students = all_students.count()
    submitted_students = page_summary['submitted_student_count'] or 0
    date_groups = []
    date_previous = None
    date_next = None
    date_student_count = 0
    date_submitted_count = 0
    date_page_count = 0
    if view_mode == 'date':
        # Older pages can lack note_date; use their upload date only as a fallback.
        scoped_pages = CourseNotebookPage.objects.filter(
            notebook=notebook, student_id__in=student_ids,
        ).annotate(effective_note_date=Coalesce('note_date', TruncDate('created_at')))
        selected_date = _parse_notebook_date(date_filter) if date_filter else _parse_notebook_date(
            scoped_pages.aggregate(latest=Max('effective_note_date'))['latest']
        )
        if selected_date:
            date_filter = selected_date.isoformat()
            day_pages = scoped_pages.filter(effective_note_date=selected_date)
            visible_pages = list(day_pages.select_related(
                'student', 'section',
            ).order_by('student__grade', 'student__class_no', 'student__number',
                       'student__name', 'student_id', 'created_at', 'id'))
            date_page_count = len(visible_pages)
            group = {'date': selected_date, 'pages': visible_pages, 'students': []}
            pages_by_student = {}
            for page in visible_pages:
                pages_by_student.setdefault(page.student_id, []).append(page)
            for student in filtered_students:
                student_pages = pages_by_student.get(student.id, [])
                group['students'].append({
                    'student': student,
                    'pages': student_pages,
                    'column_span': max(1, min(len(student_pages), 10)),
                })
            date_student_count = len(group['students'])
            date_submitted_count = len(pages_by_student)
            date_groups.append(group)
            date_previous = _parse_notebook_date(
                scoped_pages.filter(effective_note_date__lt=selected_date).aggregate(value=Max('effective_note_date'))['value']
            )
            date_next = _parse_notebook_date(
                scoped_pages.filter(effective_note_date__gt=selected_date).aggregate(value=Min('effective_note_date'))['value']
            )
    date_query_params = [('view', 'date')]
    date_query_params.extend(('target', target) for target in selected_targets)
    for key, value in (('grade', grade_filter), ('class_no', class_filter), ('q', search_query)):
        if value:
            date_query_params.append((key, value))
    view_query_params = [('target', target) for target in selected_targets]
    if search_query:
        view_query_params.append(('q', search_query))
    return render(request, 'activities/course_notebook_submission_status.html', {
        'notebook': notebook,
        'sections': sections,
        'student_rows': student_rows,
        'view_mode': view_mode,
        'date_filter': date_filter,
        'date_groups': date_groups,
        'date_previous': date_previous,
        'date_next': date_next,
        'date_student_count': date_student_count,
        'date_submitted_count': date_submitted_count,
        'date_missing_count': date_student_count - date_submitted_count,
        'date_page_count': date_page_count,
        'date_query_prefix': '?' + urlencode(date_query_params),
        'student_view_url': '?' + urlencode([('view', 'student'), *view_query_params]),
        'date_view_url': '?' + urlencode([('view', 'date'), *view_query_params]),
        'filter_data': filter_data,
        'selected_targets': selected_targets,
        'filters': {
            'grade': grade_filter,
            'class_no': class_filter,
            'q': search_query,
        },
        'summary': {
            'total_students': total_students,
            'submitted_students': submitted_students,
            'not_submitted_students': max(total_students - submitted_students, 0),
            'page_count': page_summary['page_count'] or 0,
        },
    })


@login_required
@teacher_required
@require_POST
def course_notebook_teacher_ocr_preview(request, notebook_id):
    """Convert one page from the selected date using the isolated local OCR model."""
    notebook = get_object_or_404(CourseNotebook, id=notebook_id, teacher=request.user)
    selected_date = _parse_notebook_date(request.POST.get('note_date'))
    page_id = request.POST.get('page_id', '')
    if not selected_date or not page_id.isdigit():
        return JsonResponse({'message': '노트 날짜와 페이지를 확인해 주세요.'}, status=400)
    page = get_object_or_404(
        CourseNotebookPage,
        id=int(page_id), notebook=notebook,
        student__in=notebook.target_students.all(),
    )
    page_date = page.note_date or timezone.localtime(page.created_at).date()
    if page_date != selected_date:
        return JsonResponse({'message': '선택한 날짜의 노트가 아닙니다.'}, status=400)
    if page.ocr_provider == 'rapidocr-onnx' and page.ocr_raw_text:
        return JsonResponse({'text': page.ocr_raw_text, 'cached': True})
    if page.ocr_status == CourseNotebookPage.OcrStatus.PROCESSING and page.ocr_processed_at:
        if page.ocr_processed_at > timezone.now() - timedelta(minutes=5):
            return JsonResponse({'message': '이미 변환 중인 노트입니다.'}, status=409)
    try:
        page = ensure_archive_image(page)
        page.ocr_status = CourseNotebookPage.OcrStatus.PROCESSING
        page.ocr_processed_at = timezone.now()
        page.ocr_error = ''
        page.save(update_fields=['ocr_status', 'ocr_processed_at', 'ocr_error'])
        result = recognize_notebook_image(page.processed_image.path)
        recognized_text = str(result.get('text') or '').strip()
        if not recognized_text:
            raise RuntimeError('이 이미지에서 인식된 글자가 없습니다.')
    except Exception as exc:
        page.ocr_status = CourseNotebookPage.OcrStatus.FAILED
        page.ocr_error = str(exc)[:500]
        page.ocr_processed_at = timezone.now()
        page.save(update_fields=['ocr_status', 'ocr_error', 'ocr_processed_at'])
        return JsonResponse({'message': page.ocr_error}, status=422)
    page.ocr_raw_text = recognized_text[:100_000]
    page.ocr_provider = 'rapidocr-onnx'
    page.ocr_model_version = 'korean_PP-OCRv5_rec_mobile/onnxruntime'
    page.ocr_confidence = result.get('confidence')
    page.ocr_usage = {'processing_seconds': result.get('seconds')}
    page.ocr_status = CourseNotebookPage.OcrStatus.NEEDS_REVIEW
    page.ocr_error = ''
    page.ocr_processed_at = timezone.now()
    page.save(update_fields=[
        'ocr_raw_text', 'ocr_provider', 'ocr_model_version', 'ocr_confidence',
        'ocr_usage', 'ocr_status', 'ocr_error', 'ocr_processed_at',
    ])
    return JsonResponse({'text': page.ocr_raw_text, 'cached': False})


@login_required
@teacher_required
@require_POST
def course_notebook_teacher_google_ocr_preview(request, notebook_id):
    """Compare one selected notebook page with Google Vision without changing its saved OCR."""
    notebook = get_object_or_404(CourseNotebook, id=notebook_id, teacher=request.user)
    selected_date = _parse_notebook_date(request.POST.get('note_date'))
    page_id = request.POST.get('page_id', '')
    if not selected_date or not page_id.isdigit():
        return JsonResponse({'message': '노트 날짜와 페이지를 확인해 주세요.'}, status=400)
    page = get_object_or_404(
        CourseNotebookPage, id=int(page_id), notebook=notebook,
        student__in=notebook.target_students.all(),
    )
    page_date = page.note_date or timezone.localtime(page.created_at).date()
    if page_date != selected_date:
        return JsonResponse({'message': '선택한 날짜의 노트가 아닙니다.'}, status=400)
    if page.ocr_provider == 'google-vision' and page.ocr_raw_text:
        return JsonResponse({'text': page.ocr_raw_text, 'cached': True, 'request_made': False})
    api_key = _config_value('GOOGLE_VISION_API_KEY')
    if not api_key:
        return JsonResponse({'message': '시스템 설정 센터에 Google Vision API 키가 없습니다.'}, status=422)
    try:
        page = ensure_archive_image(page)
        page.processed_image.open('rb')
        try:
            image_data = page.processed_image.read()
        finally:
            page.processed_image.close()
        text, _, _ = _google_vision_ocr(image_data, api_key)
        if not text:
            raise RuntimeError('이 사진에서 인식된 글자가 없습니다.')
    except Exception:
        return JsonResponse({
            'message': 'Google Vision 요청에 실패했습니다. API 키와 사용량을 확인해 주세요.'
        }, status=422)
    return JsonResponse({'text': text[:100_000], 'cached': False, 'request_made': True})


@login_required
@teacher_required
@require_POST
def course_notebook_teacher_ai_ocr_preview(request, notebook_id):
    """Compare the selected page with a small vision model without saving its OCR."""
    notebook = get_object_or_404(CourseNotebook, id=notebook_id, teacher=request.user)
    selected_date = _parse_notebook_date(request.POST.get('note_date'))
    page_id = request.POST.get('page_id', '')
    model = request.POST.get('model', '')
    if not selected_date or not page_id.isdigit() or model not in MODELS:
        return JsonResponse({'message': '노트 날짜, 페이지와 모델을 확인해 주세요.'}, status=400)
    page = get_object_or_404(
        CourseNotebookPage, id=int(page_id), notebook=notebook,
        student__in=notebook.target_students.all(),
    )
    page_date = page.note_date or timezone.localtime(page.created_at).date()
    if page_date != selected_date:
        return JsonResponse({'message': '선택한 날짜의 노트가 아닙니다.'}, status=400)
    key_name = 'GOOGLE_API_KEY' if MODELS[model]['provider'] == 'gemini' else 'OPENAI_API_KEY'
    api_key = next((key.strip() for key in _config_value(key_name).split(',') if key.strip()), '')
    if not api_key:
        return JsonResponse({'message': f'시스템 설정 센터에 {key_name}가 없습니다.'}, status=422)
    try:
        page = ensure_archive_image(page)
        page.processed_image.open('rb')
        try:
            image_data = page.processed_image.read()
        finally:
            page.processed_image.close()
        result = compare_notebook_image(image_data, model, api_key)
    except requests.HTTPError as error:
        status = error.response.status_code if error.response is not None else '알 수 없음'
        provider_code = ''
        if error.response is not None:
            try:
                provider_error = error.response.json().get('error') or {}
                provider_code = str(provider_error.get('code') or provider_error.get('type') or '')
            except (ValueError, AttributeError, TypeError):
                pass
        safe_codes = {'insufficient_quota', 'rate_limit_exceeded', 'billing_hard_limit_reached',
                      'model_not_found', 'invalid_api_key', 'PERMISSION_DENIED',
                      'RESOURCE_EXHAUSTED'}
        detail = f' ({provider_code})' if provider_code in safe_codes else ''
        if status == 429 and not detail and error.response is not None:
            body = error.response.text.lower()
            if any(word in body for word in ('quota', 'billing', 'credit', 'balance', 'spend')):
                detail = ' (결제 또는 사용 한도)'
            elif any(word in body for word in ('rate limit', 'too many requests', 'requests per minute')):
                detail = ' (요청 속도 제한)'
        return JsonResponse({'message': f'{model} API가 HTTP {status}{detail}를 반환했습니다. API 권한과 사용량을 확인해 주세요.'}, status=422)
    except requests.Timeout:
        return JsonResponse({'message': f'{model} API 응답 시간이 초과됐습니다.'}, status=504)
    except requests.ConnectionError:
        return JsonResponse({'message': f'서버에서 {model} API에 연결하지 못했습니다.'}, status=502)
    except Exception:
        return JsonResponse({'message': f'{model} 변환에 실패했습니다. API 권한과 서버 로그를 확인해 주세요.'}, status=422)
    return JsonResponse(result)


@login_required
@teacher_required
@require_http_methods(['GET'])
def course_notebook_student_status(request, notebook_id, student_id):
    """교사가 대상 학생 한 명의 단원별 노트 페이지를 열람한다."""
    notebook = get_object_or_404(
        CourseNotebook.objects.prefetch_related('sections'),
        id=notebook_id,
        teacher=request.user,
    )
    student = get_object_or_404(notebook.target_students, id=student_id)
    sections = list(notebook.sections.all())
    pages = list(CourseNotebookPage.objects.filter(
        notebook=notebook,
        student=student,
    ).select_related('section').order_by('section__position', 'sort_order', 'created_at', 'id'))
    student_ids_with_pages = list(notebook.target_students.filter(
        course_notebook_pages__notebook=notebook,
    ).distinct().order_by('grade', 'class_no', 'number', 'name', 'id').values_list('id', flat=True))
    student_index = student_ids_with_pages.index(student.id) if student.id in student_ids_with_pages else -1
    previous_student_id = student_ids_with_pages[student_index - 1] if student_index > 0 else None
    next_student_id = student_ids_with_pages[student_index + 1] if 0 <= student_index < len(student_ids_with_pages) - 1 else None
    pages_by_section = {}
    unassigned_pages = []
    for page in pages:
        if page.section_id:
            pages_by_section.setdefault(page.section_id, []).append(page)
        else:
            unassigned_pages.append(page)
    section_items = [
        {
            'section': section,
            'pages': pages_by_section.get(section.id, []),
            'subtree_page_count': sum(
                len(pages_by_section.get(section_id, []))
                for section_id in _section_subtree_ids(sections, section.id)
            ),
        }
        for section in sections
    ]
    return render(request, 'activities/course_notebook_student_status.html', {
        'notebook': notebook,
        'student': student,
        'section_items': section_items,
        'unassigned_pages': unassigned_pages,
        'total_page_count': len(pages),
        'written_section_count': sum(bool(item['pages']) for item in section_items),
        'last_created_at': max((page.created_at for page in pages), default=None),
        'previous_student_id': previous_student_id,
        'next_student_id': next_student_id,
    })


def _teacher_notebook_page(user, notebook_id, student_id, page_id):
    return get_object_or_404(
        CourseNotebookPage.objects.select_related('notebook', 'student', 'section'),
        id=page_id, notebook_id=notebook_id, student_id=student_id,
        notebook__teacher=user, notebook__target_students=student_id,
    )


def _teacher_notebook_reader_context(request):
    source = request.GET.get('from')
    if source == 'period':
        filters = [(key, request.GET[key]) for key in (
            'start_date', 'end_date', 'notebook', 'subject', 'grade', 'class_no', 'q', 'searched', 'page',
        ) if request.GET.get(key)]
        filters.extend(('target', target) for target in request.GET.getlist('target'))
        return {
            'from_period': True,
            'period_return_url': reverse('course_notebook_period_review') + '?' + urlencode(filters),
            'reader_query': '?' + urlencode([('from', 'period'), *filters]),
        }
    if source == 'date':
        date_filter = _parse_notebook_date(request.GET.get('note_date', ''))
        filters = [('from', 'date')]
        if date_filter:
            filters.append(('note_date', date_filter.isoformat()))
        return {
            'from_date': True,
            'date_filter': date_filter.isoformat() if date_filter else '',
            'reader_query': '?' + urlencode(filters),
        }
    return {'reader_query': ''}


@login_required
@teacher_required
@require_http_methods(['GET'])
def course_notebook_teacher_page(request, notebook_id, student_id, page_id):
    page = _teacher_notebook_page(request.user, notebook_id, student_id, page_id)
    notebook, student = page.notebook, page.student
    pages = list(CourseNotebookPage.objects.filter(
        notebook=notebook, student=student, section_id=page.section_id,
    ).order_by('sort_order', 'created_at', 'id'))
    index = next(index for index, item in enumerate(pages) if item.id == page.id)
    student_ids_with_pages = list(notebook.target_students.filter(
        course_notebook_pages__notebook=notebook,
    ).distinct().order_by('grade', 'class_no', 'number', 'name', 'id').values_list('id', flat=True))
    student_index = student_ids_with_pages.index(student.id)
    previous_student_id = student_ids_with_pages[student_index - 1] if student_index else None
    next_student_id = student_ids_with_pages[student_index + 1] if student_index + 1 < len(student_ids_with_pages) else None
    neighbor_pages = CourseNotebookPage.objects.filter(
        notebook=notebook, student_id__in=[previous_student_id, next_student_id],
    ).order_by('sort_order', 'created_at', 'id')
    neighbor_first_pages = {}
    for neighbor_id in (previous_student_id, next_student_id):
        if neighbor_id is None:
            continue
        student_pages = neighbor_pages.filter(student_id=neighbor_id)
        neighbor_first_pages[neighbor_id] = (
            student_pages.filter(section_id=page.section_id).first()
            or student_pages.order_by(F('section__position').asc(nulls_last=True), 'sort_order', 'created_at', 'id').first()
        )
    return render(request, 'activities/course_notebook_teacher_page.html', {
        'notebook': notebook, 'student': student, 'page': page,
        'pages': pages, 'current_number': index + 1,
        'previous_page': pages[index - 1] if index else None,
        'next_page': pages[index + 1] if index + 1 < len(pages) else None,
        'previous_student_page': neighbor_first_pages.get(previous_student_id),
        'next_student_page': neighbor_first_pages.get(next_student_id),
        **_teacher_notebook_reader_context(request),
    })


def _course_notebook_pdf_response(pages, *, title, filename):
    if not pages:
        raise Http404
    from PIL import Image
    pdf_images = []
    for page in pages:
        page = ensure_archive_image(page)
        page.processed_image.open('rb')
        try:
            with Image.open(page.processed_image) as image:
                pdf_images.append(image.convert('RGB').copy())
        finally:
            page.processed_image.close()
    output = io.BytesIO()
    pdf_images[0].save(
        output, format='PDF', save_all=True, append_images=pdf_images[1:],
        resolution=150.0, title=title,
    )
    output.seek(0)
    response = FileResponse(output, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


@login_required
@teacher_required
@require_http_methods(['GET'])
def course_notebook_teacher_pdf(request, notebook_id, student_id):
    notebook = get_object_or_404(CourseNotebook, id=notebook_id, teacher=request.user)
    student = get_object_or_404(notebook.target_students, id=student_id)
    pages = CourseNotebookPage.objects.filter(notebook=notebook, student=student)
    section_id = request.GET.get('section', '').strip()
    if section_id:
        if not section_id.isdigit():
            raise Http404
        get_object_or_404(notebook.sections, id=int(section_id))
        pages = pages.filter(section_id__in=_section_subtree_ids(
            list(notebook.sections.all()), int(section_id),
        ))
    return _course_notebook_pdf_response(
        list(pages.order_by('section__position', 'sort_order', 'created_at', 'id')),
        title=f'{notebook.title} - {student.name}',
        filename=f'course-notebook-{notebook.id}-student-{student.id}'
                 f'{"-section-" + section_id if section_id else ""}.pdf',
    )


@login_required
@teacher_required
@require_http_methods(['GET', 'POST'])
def course_notebook_create(request):
    current_year = timezone.localdate().year
    if request.method == 'POST':
        form_values, parsed_sections, materials, errors = read_notebook_submission(request, current_year)
        if not errors:
            target_ids = get_accessible_student_ids(request.user, request.POST.getlist('target_students'))
            with transaction.atomic():
                notebook = CourseNotebook.objects.create(
                    teacher=request.user,
                    title=form_values['title'],
                    subject=form_values['subject'],
                    academic_year=form_values['academic_year'],
                    semester=form_values['semester'],
                    description=form_values['description'],
                    cover_color=form_values['cover_color'],
                )
                notebook.target_students.set(target_ids)
                create_sections(notebook, parsed_sections)
                for uploaded in materials:
                    CourseNotebookMaterial.objects.create(
                        notebook=notebook,
                        file=uploaded,
                        original_name=uploaded.name[:255],
                        content_type=(getattr(uploaded, 'content_type', '') or '')[:120],
                        size=uploaded.size,
                    )
            messages.success(request, '교과 수업 노트를 만들었습니다.')
            return redirect('course_notebook_list')
        for error in errors:
            messages.error(request, error)
    else:
        form_values = None

    return render(
        request,
        'activities/course_notebook_form.html',
        notebook_form_context(request, current_year, form_values=form_values),
    )


@login_required
@teacher_required
@require_http_methods(['GET', 'POST'])
def course_notebook_update(request, notebook_id):
    notebook = get_object_or_404(
        CourseNotebook.objects.prefetch_related('target_students', 'sections', 'materials'),
        id=notebook_id,
        teacher=request.user,
    )
    current_year = timezone.localdate().year
    if request.method == 'POST':
        form_values, parsed_sections, materials, errors = read_notebook_submission(request, current_year)
        delete_material_ids = {
            int(value) for value in request.POST.getlist('delete_materials') if value.isdigit()
        }
        if not errors:
            posted_target_ids = request.POST.getlist('target_students')
            if not posted_target_ids and 'target_students_present' not in request.POST:
                # 브라우저의 모달 폼 처리로 필드가 통째로 누락된 경우 기존 배정을 보존한다.
                target_ids = list(notebook.target_students.values_list('id', flat=True))
            else:
                target_ids = get_accessible_student_ids(request.user, posted_target_ids)
            with transaction.atomic():
                notebook.title = form_values['title']
                notebook.subject = form_values['subject']
                notebook.academic_year = form_values['academic_year']
                notebook.semester = form_values['semester']
                notebook.description = form_values['description']
                notebook.cover_color = form_values['cover_color']
                notebook.save(update_fields=[
                    'title', 'subject', 'academic_year', 'semester',
                    'description', 'cover_color', 'updated_at',
                ])
                notebook.target_students.set(target_ids)
                sync_sections(notebook, parsed_sections)
                materials_to_delete = list(notebook.materials.filter(id__in=delete_material_ids))
                for material in materials_to_delete:
                    material.delete()
                    transaction.on_commit(lambda item=material: item.file.delete(save=False))
                for uploaded in materials:
                    CourseNotebookMaterial.objects.create(
                        notebook=notebook,
                        file=uploaded,
                        original_name=uploaded.name[:255],
                        content_type=(getattr(uploaded, 'content_type', '') or '')[:120],
                        size=uploaded.size,
                    )
            messages.success(request, '교과 수업 노트를 수정했습니다.')
            return redirect(f"{reverse('course_notebook_list')}#course-notebook-{notebook.id}")
        for error in errors:
            messages.error(request, error)
    else:
        form_values = None

    return render(
        request,
        'activities/course_notebook_form.html',
        notebook_form_context(
            request, current_year, notebook=notebook, form_values=form_values,
        ),
    )


@login_required
@teacher_required
@require_POST
def course_notebook_delete(request, notebook_id):
    notebook = get_object_or_404(CourseNotebook, id=notebook_id, teacher=request.user)
    files = [
        (field.storage, field.name)
        for page in notebook.pages.only('image', 'processed_image').iterator()
        for field in (page.image, page.processed_image)
        if field.name
    ]
    files.extend(
        (material.file.storage, material.file.name)
        for material in notebook.materials.only('file').iterator()
        if material.file.name
    )
    with transaction.atomic():
        notebook.delete()  # 학생 페이지와 포스트잇도 함께 삭제한다.
        for storage, name in files:
            transaction.on_commit(lambda storage=storage, name=name: storage.delete(name))
    messages.success(request, '교과 수업 노트와 제출된 학생 자료를 삭제했습니다.')
    return redirect('course_notebook_list')


def _student_profile_for(user):
    student = Student.objects.filter(email=user.email).first()
    return student or getattr(user, 'student', None)


@login_required
@require_http_methods(['GET'])
def student_course_notebook_availability(request, notebook_id):
    if getattr(request.user, 'role', None) != 'STUDENT':
        raise Http404
    student = _student_profile_for(request.user)
    available = bool(student and CourseNotebook.objects.filter(
        id=notebook_id, target_students=student, is_archived=False,
    ).exists())
    if not available:
        return JsonResponse({'available': False, 'redirect_url': reverse('dashboard')}, status=410)
    return JsonResponse({'available': True})


@login_required
@require_http_methods(['GET', 'POST'])
@_redirect_missing_student_notebook
def student_course_notebook(request, notebook_id):
    if getattr(request.user, 'role', None) != 'STUDENT':
        raise Http404
    student = _student_profile_for(request.user)
    if not student:
        messages.error(request, '학생 정보가 연결되어 있지 않습니다.')
        return redirect('dashboard')

    notebook = get_object_or_404(
        CourseNotebook.objects.select_related('teacher'),
        id=notebook_id,
        target_students=student,
        is_archived=False,
    )
    sections = list(notebook.sections.all())
    requested_section_id = (
        request.GET.get('section', '').strip()
        or request.POST.get('section', '').strip()
    )
    active_section = None
    if requested_section_id and requested_section_id != 'general':
        try:
            requested_section_pk = int(requested_section_id)
        except (TypeError, ValueError):
            raise Http404
        active_section = next(
            (section for section in sections if section.id == requested_section_pk), None
        )
        if not active_section:
            raise Http404
    if request.method == 'POST':
        uploads = request.FILES.getlist('image')
        date_value = request.POST.get('note_date', '').strip()
        note_date = _parse_notebook_date(date_value) if date_value else timezone.localdate()
        rotation_values = request.POST.getlist('photo_rotation')
        native_document_scan = (
            request.POST.get('native_document_scan') == '1'
            and 'IngridStudentAndroid/' in request.META.get('HTTP_USER_AGENT', '')
        )
        memo = request.POST.get('memo', '').strip()
        if not uploads:
            messages.error(request, '촬영한 노트 사진을 선택해 주세요.')
        elif len(uploads) > 30:
            messages.error(request, '한 번에 최대 30장까지 올릴 수 있습니다.')
        elif rotation_values and (len(rotation_values) != len(uploads) or any(value not in PHOTO_ROTATIONS for value in rotation_values)):
            messages.error(request, '사진 회전 정보를 확인해 주세요.')
        elif any(not (getattr(uploaded, 'content_type', '') or '').startswith('image/') for uploaded in uploads):
            messages.error(request, '모든 파일이 이미지인지 확인해 주세요.')
        elif any(uploaded.size > 12 * 1024 * 1024 for uploaded in uploads):
            messages.error(request, '사진 한 장의 크기는 12MB 이하여야 합니다.')
        elif len(memo) > 200:
            messages.error(request, '메모는 200자 이내로 입력해 주세요.')
        elif note_date is None:
            messages.error(request, '노트 날짜를 확인해 주세요.')
        elif sections and not active_section:
            messages.error(request, '목차에서 노트를 저장할 단원을 선택해 주세요.')
        else:
            if not rotation_values:
                rotation_values = ['0'] * len(uploads)
            try:
                for index, uploaded in enumerate(uploads, start=1):
                    try:
                        _validate_notebook_image(uploaded)
                    except ValueError as exc:
                        raise ValueError(f'{index}번째 {exc}') from exc
                prepared_uploads = [
                    _rotated_notebook_image(uploaded, PHOTO_ROTATIONS[rotation]) if rotation != '0' else uploaded
                    for uploaded, rotation in zip(uploads, rotation_values)
                ]
            except (UnidentifiedImageError, OSError, ValueError) as exc:
                messages.error(request, str(exc) if isinstance(exc, ValueError) else '사진을 처리할 수 없습니다. 다시 촬영해 주세요.')
                prepared_uploads = None
            if prepared_uploads is not None:
                with transaction.atomic():
                    CourseNotebook.objects.select_for_update().get(pk=notebook.pk)
                    last_order = CourseNotebookPage.objects.filter(
                        notebook=notebook, student=student, section=active_section,
                    ).aggregate(last=Max('sort_order'))['last'] or 0
                    created_pages = [CourseNotebookPage.objects.create(
                        notebook=notebook, student=student, section=active_section,
                        image=uploaded, memo=memo, note_date=note_date, sort_order=last_order + index,
                    ) for index, uploaded in enumerate(prepared_uploads, start=1)]
                    if native_document_scan:
                        for page in created_pages:
                            accept_native_document_scan(page)
                messages.success(request, f'노트 사진 {len(created_pages)}장을 저장했습니다. A4 문서로 정리합니다.')
                page_url = reverse('student_course_notebook_page', args=[created_pages[0].id])
                return redirect(f'{page_url}?uploaded={len(created_pages)}')

    all_pages = list(notebook.pages.filter(student=student).select_related('section').order_by('section__position', 'sort_order', 'created_at', 'id'))
    common_context = {
        'notebook': notebook,
        'student': student,
        'sections': sections,
        'materials': notebook.materials.all(),
        'sticky_colors': CourseNotebookStickyNote.COLOR_CHOICES,
    }
    if active_section or (not sections and requested_section_id == 'general'):
        section_pages = [page for page in all_pages if page.section_id == getattr(active_section, 'id', None)]
        return render(request, 'activities/student_course_notebook_section.html', {
            **common_context,
            'active_section': active_section,
            'pages': section_pages,
            'section_query_value': active_section.id if active_section else 'general',
        })

    pages_by_section = {}
    unassigned_pages = []
    for page in all_pages:
        if page.section_id:
            pages_by_section.setdefault(page.section_id, []).append(page)
        else:
            unassigned_pages.append(page)
    section_items = [
        {'section': section, 'pages': pages_by_section.get(section.id, [])}
        for section in sections
    ]
    return render(request, 'activities/student_course_notebook.html', {
        **common_context,
        'section_items': section_items,
        'unassigned_pages': unassigned_pages,
        'total_page_count': len(all_pages),
    })


@login_required
@require_POST
def student_course_notebook_reorder(request, notebook_id):
    if getattr(request.user, 'role', None) != 'STUDENT':
        raise Http404
    student = _student_profile_for(request.user)
    notebook = get_object_or_404(CourseNotebook, id=notebook_id, target_students=student, is_archived=False)
    try:
        payload = json.loads(request.body)
        if not isinstance(payload, dict):
            raise ValueError
    except (ValueError, TypeError):
        return JsonResponse({'message': '순서 정보를 확인해 주세요.'}, status=400)
    if 'move_page_id' in payload:
        page_id = payload.get('move_page_id')
        target_id = payload.get('target_section_id')
        before_id = payload.get('before_page_id')
        if type(page_id) is not int or (target_id != 'general' and type(target_id) is not int):
            return JsonResponse({'message': '이동할 노트와 단원을 확인해 주세요.'}, status=400)
        if before_id is not None and type(before_id) is not int:
            return JsonResponse({'message': '이동할 위치를 확인해 주세요.'}, status=400)
        if target_id != 'general' and not notebook.sections.filter(id=target_id).exists():
            return JsonResponse({'message': '이동할 단원을 확인해 주세요.'}, status=400)
        target_id = None if target_id == 'general' else target_id
        with transaction.atomic():
            CourseNotebook.objects.select_for_update().get(pk=notebook.pk)
            page = CourseNotebookPage.objects.filter(notebook=notebook, student=student, id=page_id).first()
            if page is None:
                return JsonResponse({'message': '이동할 노트를 찾을 수 없습니다.'}, status=404)
            source_id = page.section_id
            source_pages = list(CourseNotebookPage.objects.filter(
                notebook=notebook, student=student, section_id=source_id,
            ).exclude(id=page_id).order_by('sort_order', 'created_at', 'id'))
            target_pages = source_pages if source_id == target_id else list(CourseNotebookPage.objects.filter(
                notebook=notebook, student=student, section_id=target_id,
            ).order_by('sort_order', 'created_at', 'id'))
            if before_id is not None and before_id not in {item.id for item in target_pages}:
                return JsonResponse({'message': '이동할 위치가 변경되었습니다. 새로고침해 주세요.'}, status=409)
            insert_at = next((index for index, item in enumerate(target_pages) if item.id == before_id), len(target_pages))
            target_pages.insert(insert_at, page)
            page.section_id = target_id
            for pages_in_section in (source_pages, target_pages) if source_id != target_id else (target_pages,):
                for position, item in enumerate(pages_in_section, start=1):
                    item.sort_order = position
                CourseNotebookPage.objects.bulk_update(pages_in_section, ['section', 'sort_order'])
        return JsonResponse({'message': '노트 위치를 저장했습니다.'})
    try:
        page_ids = payload['page_ids']
        section_id = payload.get('section_id')
    except (TypeError, KeyError):
        return JsonResponse({'message': '순서 정보를 확인해 주세요.'}, status=400)
    if not isinstance(page_ids, list) or not page_ids or any(type(value) is not int for value in page_ids) or len(set(page_ids)) != len(page_ids):
        return JsonResponse({'message': '순서 정보를 확인해 주세요.'}, status=400)
    if section_id != 'general':
        if type(section_id) is not int or not notebook.sections.filter(id=section_id).exists():
            return JsonResponse({'message': '단원 정보를 확인해 주세요.'}, status=400)
    else:
        section_id = None
    with transaction.atomic():
        CourseNotebook.objects.select_for_update().get(pk=notebook.pk)
        pages = list(CourseNotebookPage.objects.filter(
            notebook=notebook, student=student, section_id=section_id,
        ))
        if len(pages) != len(page_ids) or {page.id for page in pages} != set(page_ids):
            return JsonResponse({'message': '이 단원의 페이지 목록이 변경되었습니다. 새로고침해 주세요.'}, status=409)
        by_id = {page.id: page for page in pages}
        for position, page_id in enumerate(page_ids, start=1):
            by_id[page_id].sort_order = position
        CourseNotebookPage.objects.bulk_update(pages, ['sort_order'])
    return JsonResponse({'message': '노트 순서를 저장했습니다.'})


def _student_notebook_page(user, page_id):
    if getattr(user, 'role', None) != 'STUDENT':
        raise Http404
    student = _student_profile_for(user)
    if not student:
        raise Http404
    return get_object_or_404(
        CourseNotebookPage.objects.select_related('notebook'),
        id=page_id,
        student=student,
        notebook__target_students=student,
        notebook__is_archived=False,
    )


def _student_notebook_review(page):
    note_date = page.note_date or timezone.localdate(page.created_at)
    exemplars = CourseNotebookExemplar.objects.filter(
        teacher_id=page.notebook.teacher_id, subject=page.notebook.subject,
        note_date=note_date, revision__gt=0,
    )
    assessments = CourseNotebookAssessment.objects.filter(
        exemplar__in=exemplars, student_id=page.student_id,
    ).exclude(distributed_result={}).select_related('exemplar').order_by('-updated_at', '-id')
    linked = assessments.filter(exemplar__source_pages=page).first()
    if linked:
        return linked.exemplar, linked

    linked_model = exemplars.filter(source_pages=page).order_by('-updated_at', '-id').first()
    legacy = assessments.filter(exemplar__source_pages__isnull=True).first()
    if legacy:
        # Older assessments describe a student and lesson date, without source page IDs.
        # They can be attributed if the student's uploads that day share one notebook and unit.
        other_unit_exists = CourseNotebookPage.objects.filter(
            student_id=page.student_id,
            notebook__teacher_id=page.notebook.teacher_id, notebook__subject=page.notebook.subject,
        ).filter(
            Q(note_date=note_date) | Q(note_date__isnull=True, created_at__date=note_date),
        ).exclude(notebook_id=page.notebook_id, section_id=page.section_id).exists()
        if not other_unit_exists:
            return legacy.exemplar, legacy
    return linked_model, None


@login_required
@require_http_methods(['GET'])
@_redirect_missing_student_notebook
def student_course_notebook_page(request, page_id):
    """학생의 여러 촬영 페이지를 A4 책장 형태로 보여준다."""
    page = _student_notebook_page(request.user, page_id)
    page = CourseNotebookPage.objects.select_related(
        'notebook', 'section', 'student'
    ).prefetch_related('sticky_notes').get(id=page.id)
    archive_pages = list(CourseNotebookPage.objects.filter(
        notebook=page.notebook, student=page.student, section_id=page.section_id,
    ).select_related('section').order_by('sort_order', 'created_at', 'id'))
    current_index = next(index for index, item in enumerate(archive_pages) if item.id == page.id)
    try:
        uploaded_count = int(request.GET.get('uploaded', '0'))
    except (TypeError, ValueError):
        uploaded_count = 0
    if not 1 <= uploaded_count <= 30:
        uploaded_count = 0
    exemplar, assessment = _student_notebook_review(page)
    from_overview = request.GET.get('from') == 'overview'
    return render(request, 'activities/student_course_notebook_page.html', {
        'page': page,
        'notebook': page.notebook,
        'archive_pages': archive_pages,
        'from_overview': from_overview,
        'reader_query': '?from=overview' if from_overview else '',
        'model_note': exemplar,
        'assessment': assessment.distributed_result if assessment else None,
        'assessment_score': assessment.distributed_result['score'] if assessment else None,
        'current_number': current_index + 1,
        'page_count': len(archive_pages),
        'previous_page': archive_pages[current_index - 1] if current_index else None,
        'next_page': archive_pages[current_index + 1] if current_index + 1 < len(archive_pages) else None,
        'uploaded_count': uploaded_count,
    })


@login_required
@require_http_methods(['GET', 'POST'])
@_redirect_missing_student_notebook
def student_course_notebook_page_edit(request, page_id):
    """학생이 자신이 제출한 노트 한 페이지를 수정하거나 삭제한다."""
    page = _student_notebook_page(request.user, page_id)
    detail_url = reverse('student_course_notebook_page', args=[page.id])
    deleted_url = reverse('student_course_notebook', args=[page.notebook_id])
    if request.GET.get('from') == 'overview':
        detail_url += '?from=overview'
    else:
        section_value = page.section_id or 'general'
        deleted_url += f'?section={section_value}#sectionNotes'
    return _edit_course_notebook_page(request, page, detail_url, deleted_url)


@login_required
@teacher_required
@require_http_methods(['GET', 'POST'])
def course_notebook_teacher_page_edit(request, notebook_id, student_id, page_id):
    page = _teacher_notebook_page(request.user, notebook_id, student_id, page_id)
    detail_url = reverse('course_notebook_teacher_page', args=[notebook_id, student_id, page_id])
    detail_url += _teacher_notebook_reader_context(request)['reader_query']
    deleted_url = reverse('course_notebook_student_status', args=[notebook_id, student_id])
    return _edit_course_notebook_page(request, page, detail_url, deleted_url)


def _edit_course_notebook_page(request, page, detail_url, deleted_url):
    sections = list(page.notebook.sections.all())
    edit_context = {
        'page': page, 'notebook': page.notebook, 'sections': sections, 'detail_url': detail_url,
    }
    if request.method == 'POST':
        action = request.POST.get('action')
        if action not in ('save', 'delete'):
            raise Http404
        if action == 'delete':
            files = [(field.storage, field.name) for field in (page.image, page.processed_image) if field.name]
            with transaction.atomic():
                page.delete()  # 연결된 포스트잇도 함께 삭제한다.
                for storage, name in files:
                    transaction.on_commit(lambda storage=storage, name=name: storage.delete(name))
            messages.success(request, '선택한 노트 페이지를 삭제했습니다.')
            return redirect(deleted_url)

        memo = request.POST.get('memo', '').strip()
        date_value = request.POST.get('note_date', '').strip()
        note_date = _parse_notebook_date(date_value) if date_value else (page.note_date or timezone.localdate())
        uploaded = request.FILES.get('image')
        rotation_value = request.POST.get('photo_rotation', '0')
        requested_section = request.POST.get('section', '')
        section = next((item for item in sections if str(item.id) == requested_section), None)
        if len(memo) > 200:
            messages.error(request, '노트 페이지 제목은 200자 이내로 입력해 주세요.')
        elif note_date is None:
            messages.error(request, '노트 날짜를 확인해 주세요.')
        elif sections and section is None:
            messages.error(request, '노트를 저장할 단원을 선택해 주세요.')
        elif uploaded and not (getattr(uploaded, 'content_type', '') or '').startswith('image/'):
            messages.error(request, '이미지 파일을 선택해 주세요.')
        elif uploaded and uploaded.size > 12 * 1024 * 1024:
            messages.error(request, '사진 한 장의 크기는 12MB 이하여야 합니다.')
        elif rotation_value not in PHOTO_ROTATIONS:
            messages.error(request, '사진 회전 정보를 확인해 주세요.')
        else:
            rotation = PHOTO_ROTATIONS[rotation_value]
            if uploaded:
                try:
                    _validate_notebook_image(uploaded)
                except ValueError as exc:
                    messages.error(request, str(exc))
                    return render(request, 'activities/student_course_notebook_page_edit.html', edit_context)
            if rotation:
                try:
                    source = uploaded or page.image
                    source.open('rb')
                    uploaded = _rotated_notebook_image(source, rotation)
                except (UnidentifiedImageError, OSError, ValueError):
                    messages.error(request, '회전할 사진을 읽을 수 없습니다. 다른 이미지를 선택해 주세요.')
                    return render(request, 'activities/student_course_notebook_page_edit.html', edit_context)
            old_files = []
            if uploaded:
                old_files = [(field.storage, field.name) for field in (page.image, page.processed_image) if field.name]
                page.image = uploaded
                page.processed_image = ''
                page.source_hash = ''
                page.processing_version = 1
                page.ocr_status = CourseNotebookPage.OcrStatus.UPLOADED
                page.ocr_raw_text = ''
                page.ocr_corrected_text = ''
                page.ocr_layout = {}
                page.ocr_provider = ''
                page.ocr_model_version = ''
                page.ocr_confidence = None
                page.ocr_error = ''
                page.ocr_usage = {}
                page.ocr_processed_at = None
            page.memo = memo
            page.note_date = note_date
            if sections:
                if page.section_id != section.id:
                    last_order = CourseNotebookPage.objects.filter(
                        notebook=page.notebook, student=page.student, section=section,
                    ).aggregate(last=Max('sort_order'))['last'] or 0
                    page.sort_order = last_order + 1
                page.section = section
            with transaction.atomic():
                page.save()
                if uploaded:
                    page.sticky_notes.all().delete()
                    for storage, name in old_files:
                        transaction.on_commit(lambda storage=storage, name=name: storage.delete(name))
            messages.success(request, '노트 페이지를 수정했습니다.')
            return redirect(detail_url)

    return render(request, 'activities/student_course_notebook_page_edit.html', edit_context)


@login_required
@require_http_methods(['GET'])
@_redirect_missing_student_notebook
def course_notebook_archive_pdf(request, notebook_id):
    """학생 본인의 노트 이미지를 시간순 A4 PDF 한 파일로 묶는다."""
    if getattr(request.user, 'role', None) != 'STUDENT':
        raise Http404
    student = _student_profile_for(request.user)
    notebook = get_object_or_404(
        CourseNotebook, id=notebook_id, target_students=student, is_archived=False,
    )
    pages = list(CourseNotebookPage.objects.filter(
        notebook=notebook, student=student,
    ).order_by('section__position', 'sort_order', 'created_at', 'id'))
    return _course_notebook_pdf_response(
        pages, title=notebook.title, filename=f'course-notebook-{notebook.id}.pdf',
    )


@login_required
@require_POST
@_redirect_missing_student_notebook
def course_notebook_page_archive_process(request, page_id):
    """OCR 비용 없이 현재 사진만 A4 문서 이미지로 보정한다."""
    page = _student_notebook_page(request.user, page_id)
    try:
        page = ensure_archive_image(page)
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        return JsonResponse({
            'message': '원본 사진을 읽을 수 없습니다. 노트 수정에서 사진을 다시 올려 주세요.',
            'edit_url': reverse('student_course_notebook_page_edit', args=[page.id]),
        }, status=422)
    return JsonResponse({
        'message': 'A4 문서 보정이 완료되었습니다.',
        'processed_image_url': page.processed_image.url,
    })


@login_required
@require_POST
@_redirect_missing_student_notebook
def course_notebook_page_process(request, page_id):
    """원본을 보정하고 설정된 OCR 제공자로 텍스트를 한 번 추출한다."""
    page = _student_notebook_page(request.user, page_id)
    if (
        page.ocr_status == CourseNotebookPage.OcrStatus.PROCESSING
        and page.ocr_processed_at
        and page.ocr_processed_at > timezone.now() - timedelta(minutes=5)
    ):
        return JsonResponse({'message': '이미 변환 중입니다.'}, status=409)
    page = process_course_notebook_page(page)
    payload = {
        'status': page.ocr_status,
        'status_label': page.get_ocr_status_display(),
        'text': page.ocr_corrected_text or page.ocr_raw_text,
        'error': page.ocr_error,
        'processed_image_url': page.processed_image.url if page.processed_image else '',
        'provider': page.ocr_provider,
    }
    if page.ocr_status == CourseNotebookPage.OcrStatus.FAILED:
        payload['message'] = page.ocr_error or '이미지 처리에 실패했습니다.'
        return JsonResponse(payload, status=422)
    payload['message'] = '이미지 보정과 텍스트 변환이 완료되었습니다.'
    return JsonResponse(payload)


@login_required
@require_POST
@_redirect_missing_student_notebook
def course_notebook_page_text_update(request, page_id):
    """학생이 OCR 결과를 확인하거나 직접 보완한 텍스트를 저장한다."""
    page = _student_notebook_page(request.user, page_id)
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'message': '요청 내용을 확인할 수 없습니다.'}, status=400)

    corrected_text = str(payload.get('text', '')).strip()
    if len(corrected_text) > 100_000:
        return JsonResponse({'message': '노트 텍스트는 100,000자 이내로 저장해 주세요.'}, status=400)

    page.ocr_corrected_text = corrected_text
    if corrected_text:
        page.ocr_status = CourseNotebookPage.OcrStatus.REVIEWED
    elif page.ocr_raw_text:
        page.ocr_status = CourseNotebookPage.OcrStatus.COMPLETED
    else:
        page.ocr_status = CourseNotebookPage.OcrStatus.UPLOADED
    page.save(update_fields=['ocr_corrected_text', 'ocr_status'])
    return JsonResponse({
        'message': '노트 텍스트를 저장했습니다.',
        'status': page.ocr_status,
        'status_label': page.get_ocr_status_display(),
    })


def _bounded_decimal(value, minimum, maximum):
    number = float(value)
    return round(max(minimum, min(maximum, number)), 2)


def _sticky_geometry(payload, defaults):
    width = _bounded_decimal(payload.get('width', defaults['width']), 12, 80)
    height = _bounded_decimal(payload.get('height', defaults['height']), 10, 80)
    return {
        'x': _bounded_decimal(payload.get('x', defaults['x']), 0, 100 - width),
        'y': _bounded_decimal(payload.get('y', defaults['y']), 0, 100 - height),
        'width': width,
        'height': height,
    }


@login_required
@require_POST
def course_notebook_sticky_create(request, page_id):
    page = _student_notebook_page(request.user, page_id)
    try:
        payload = json.loads(request.body or '{}')
        geometry = _sticky_geometry(payload, {'x': 8, 'y': 8, 'width': 32, 'height': 24})
        note = CourseNotebookStickyNote.objects.create(
            page=page,
            content=str(payload.get('content', ''))[:1000],
            **geometry,
            color=payload.get('color') if payload.get('color') in dict(CourseNotebookStickyNote.COLOR_CHOICES) else 'YELLOW',
        )
    except (TypeError, ValueError, json.JSONDecodeError):
        return JsonResponse({'status': 'error', 'message': '메모 정보가 올바르지 않습니다.'}, status=400)
    return JsonResponse({
        'status': 'success',
        'note': {'id': note.id, 'update_url': reverse('course_notebook_sticky_update', args=[note.id])},
    })


@login_required
@require_POST
def course_notebook_sticky_update(request, note_id):
    if getattr(request.user, 'role', None) != 'STUDENT':
        raise Http404
    student = _student_profile_for(request.user)
    if not student:
        raise Http404
    note = get_object_or_404(
        CourseNotebookStickyNote.objects.select_related('page'),
        id=note_id,
        page__student=student,
        page__notebook__target_students=student,
        page__notebook__is_archived=False,
    )
    try:
        payload = json.loads(request.body or '{}')
        if payload.get('delete'):
            note.delete()
            return JsonResponse({'status': 'success', 'deleted': True})
        note.content = str(payload.get('content', note.content))[:1000]
        geometry = _sticky_geometry(payload, {
            'x': note.x, 'y': note.y, 'width': note.width, 'height': note.height,
        })
        note.x = geometry['x']
        note.y = geometry['y']
        note.width = geometry['width']
        note.height = geometry['height']
        if payload.get('color') in dict(CourseNotebookStickyNote.COLOR_CHOICES):
            note.color = payload['color']
        note.save(update_fields=['content', 'x', 'y', 'width', 'height', 'color', 'updated_at'])
    except (TypeError, ValueError, json.JSONDecodeError):
        return JsonResponse({'status': 'error', 'message': '메모 정보가 올바르지 않습니다.'}, status=400)
    return JsonResponse({'status': 'success'})
