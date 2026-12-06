# 엑셀/워드 출력 (submission_export_excel 등)

import logging
import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from django.shortcuts import render, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.utils import timezone
from urllib.parse import quote
from django.db.models import Q
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

# 엑셀 및 워드 라이브러리
from openpyxl import Workbook
from openpyxl.styles import Alignment
from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Mm, Pt, RGBColor

# 커스텀 데코레이터 및 모델 임포트
from accounts.decorators import teacher_required
from ..models import Activity, Answer, submission_snapshot_content

logger = logging.getLogger(__name__)


def answer_export_headers(activity):
    titles = (activity.q1_title, activity.q2_title, activity.q3_title)
    return ['학년', '반', '번호', '이름'] + [
        f'[문항{index}] {title.strip()}' if title and title.strip() else None
        for index, title in enumerate(titles, start=1)
    ]

def answer_items_for_excel(answer, revision, content):
    if revision:
        snapshot = revision.content_snapshot or {}
        if any(str(page or '').strip() for page in snapshot.get('notebook_pages') or []):
            return content, '', ''
        items = tuple(snapshot.get(field) or '' for field in ('ans_q1', 'ans_q2', 'ans_q3'))
    else:
        items = (answer.ans_q1 or '', answer.ans_q2 or '', answer.ans_q3 or '')
    return items if any(item.strip() for item in items) else (content, '', '')


def submitted_answer_rows(activity, request):
    question = activity.questions.first()
    if question is None:
        return []

    students = activity.target_students.all()
    selected_classes = Q()
    for target in request.GET.getlist('target'):
        grade, separator, class_no = target.partition('_')
        if separator and grade.isdecimal() and class_no.isdecimal():
            selected_classes |= Q(grade=grade, class_no=class_no)
    if selected_classes:
        students = students.filter(selected_classes)
    name_query = request.GET.get('q')
    if name_query:
        students = students.filter(name__contains=name_query)

    answers = (
        Answer.objects.filter(question=question, student__in=students, submitted_at__isnull=False)
        .select_related('student__school', 'question__activity')
        .prefetch_related('submission_revisions')
        .order_by('student__grade', 'student__class_no', 'student__number', 'pk')
    )
    rows = []
    for answer in answers:
        if answer.absence_type:
            continue
        revision = answer.latest_submission_revision()
        content = (
            submission_snapshot_content(revision.content_snapshot, activity)
            if revision else answer.display_content
        )
        if content.strip():
            rows.append({
                'student': answer.student,
                'content': content,
                'answer_items': answer_items_for_excel(answer, revision, content),
                'question': question.content,
                'submitted_at': revision.submitted_at if revision else answer.submitted_at,
            })
    return rows


# [1] 학생 순수 답안 엑셀 내보내기 (제출 현황 페이지용)
@login_required
@teacher_required
def submission_export_excel(request, activity_id):
    activity = get_object_or_404(Activity, id=activity_id, teacher=request.user)
    
    # 1. 엑셀 파일 생성
    wb = Workbook()
    ws = wb.active
    ws.title = "학생답안목록"
    
    ws.append(answer_export_headers(activity))
    centered = Alignment(horizontal='center', vertical='center')
    answer_alignment = Alignment(horizontal='left', vertical='top', wrap_text=True)
    question_heading_alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
    for column, width in zip('ABCDEFG', (5, 5, 5, 8, 50, 50, 50)):
        ws.column_dimensions[column].width = width
        header_cell = ws[f'{column}1']
        header_cell.alignment = question_heading_alignment if column in 'EFG' else centered
        header_cell.data_type = 's'
    
    for row in submitted_answer_rows(activity, request):
        student = row['student']
        ws.append([student.grade, student.class_no, student.number, student.name, *row['answer_items']])
        cells = ws[ws.max_row]
        for cell in cells[:4]:
            cell.alignment = centered
        for cell in cells[4:]:
            cell.alignment = answer_alignment
            cell.data_type = 's'

    # 4. 파일 다운로드 응답 생성
    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    now = timezone.localtime(timezone.now())
    filename = f"학생답안_{activity.title}_{now.strftime('%m%d')}.xlsx"
    
    # 한글 파일명 깨짐 방지
    from urllib.parse import quote
    response['Content-Disposition'] = f"attachment; filename*=UTF-8''{quote(filename)}"
    wb.save(response)
    
    return response

# [2] AI 분석 결과 통합 엑셀 내보내기 (결과 분석 페이지용)
@login_required
@teacher_required
def analysis_export_excel(request, activity_id):
    activity = get_object_or_404(Activity, id=activity_id, teacher=request.user)
    question = activity.questions.first()
    
    # 1. 엑셀 파일 생성
    wb = Workbook()
    ws = wb.active
    ws.title = "AI 분석 결과"
    
    # 1. 헤더 동적 생성 (설계도 반영)
    headers = ['학년', '반', '번호', '이름']
    headers.append(activity.q1_title)
    if activity.q2_title: headers.append(activity.q2_title)
    if activity.q3_title: headers.append(activity.q3_title)
    headers.extend(['AI 분석 결과', '분석일시'])
    
    ws.append(headers)
    
    # 2. 데이터 추출
    students = activity.target_students.all().order_by('grade', 'class_no', 'number')
    for s in students:
        answer = Answer.objects.filter(student=s, question=question).first()
        
        row = [s.grade, s.class_no, s.number, s.name]
        
        if answer:
            row.append(answer.ans_q1 if answer.ans_q1 else "")
            if activity.q2_title: row.append(answer.ans_q2 if answer.ans_q2 else "")
            if activity.q3_title: row.append(answer.ans_q3 if answer.ans_q3 else "")
            row.append(answer.ai_result if answer.ai_result else "")
            ai_updated_at = timezone.localtime(answer.ai_updated_at) if answer.ai_updated_at else None
            row.append(ai_updated_at.strftime('%Y-%m-%d %H:%M') if ai_updated_at else "")
        else:
            # 미제출 학생 처리
            row.append("(미제출)")
            if activity.q2_title: row.append("")
            if activity.q3_title: row.append("")
            row.extend(["", ""])
            
        ws.append(row)
    
    # 4. 파일 다운로드 응답 생성
    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    now = timezone.localtime(timezone.now())
    filename = f"AI_분석결과_{activity.title}_{now.strftime('%m%d')}.xlsx"
    
    # 한글 파일명 깨짐 방지 처리
    response['Content-Disposition'] = f"attachment; filename*=UTF-8''{quote(filename)}"
    wb.save(response)
    
    return response

def format_answer_sheet_table(table, padding):
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    properties = table._tbl.tblPr
    borders = OxmlElement('w:tblBorders')
    for edge in ('top', 'left', 'bottom', 'right', 'insideH', 'insideV'):
        border = OxmlElement(f'w:{edge}')
        border.set(qn('w:val'), 'single')
        border.set(qn('w:sz'), '6')
        border.set(qn('w:color'), '666666')
        borders.append(border)
    properties.insert_element_before(borders, 'w:tblLayout', 'w:tblLook')

    margins = OxmlElement('w:tblCellMar')
    for edge, points in zip(('top', 'left', 'bottom', 'right'), padding):
        margin = OxmlElement(f'w:{edge}')
        margin.set(qn('w:w'), str(Pt(points).twips))
        margin.set(qn('w:type'), 'dxa')
        margins.append(margin)
    properties.insert_element_before(margins, 'w:tblLook')


def build_answer_sheets_docx(activity, rows):
    doc = Document()
    section = doc.sections[0]
    section.page_width = Mm(210)
    section.page_height = Mm(297)
    section.top_margin = section.bottom_margin = Mm(12)
    section.left_margin = section.right_margin = Mm(12)
    # The default Word document grid can expand each Korean text line.
    grid = section._sectPr.find(qn('w:docGrid'))
    if grid is not None:
        section._sectPr.remove(grid)

    for style_name, size, bold in [('Normal', 10, False), ('Title', 14, True), ('Heading 2', 11, True)]:
        style = doc.styles[style_name]
        style.font.name = 'Malgun Gothic'
        style.font.size = Pt(size)
        style.font.bold = bold
        style.font.color.rgb = RGBColor(0, 0, 0)
        style.element.get_or_add_rPr().get_or_add_rFonts().set(qn('w:eastAsia'), 'Malgun Gothic')
        style.paragraph_format.space_before = Pt(0)
        style.paragraph_format.space_after = Pt(0)
        style.paragraph_format.line_spacing = Pt(20 if style_name == 'Title' else 15.5)

    title_properties = doc.styles['Title'].element.get_or_add_pPr()
    title_border = title_properties.find(qn('w:pBdr'))
    if title_border is not None:
        title_properties.remove(title_border)

    answer_style = doc.styles.add_style('Answer Box', WD_STYLE_TYPE.PARAGRAPH)
    answer_style.base_style = doc.styles['Normal']
    answer_format = answer_style.paragraph_format
    answer_format.left_indent = answer_format.right_indent = Pt(9)
    answer_format.line_spacing = Pt(15.5)
    # Identical paragraph borders form a box without table gridlines or row pagination.
    borders = OxmlElement('w:pBdr')
    for edge in ('top', 'left', 'bottom', 'right', 'between'):
        border = OxmlElement(f'w:{edge}')
        border.set(qn('w:val'), 'nil' if edge == 'between' else 'single')
        if edge != 'between':
            border.set(qn('w:sz'), '6')
            border.set(qn('w:space'), '8')
            border.set(qn('w:color'), '666666')
        borders.append(border)
    answer_style.element.get_or_add_pPr().insert_element_before(borders, 'w:spacing', 'w:ind')

    if not rows:
        doc.add_paragraph('다운로드할 제출 완료 답안이 없습니다.')

    for index, row in enumerate(rows):
        student = row['student']
        submitted_at = timezone.localtime(row['submitted_at']).strftime('%Y-%m-%d %H:%M')
        student_info = f'{student.grade}학년 {student.class_no}반 {student.number}번 {student.name}'
        if student.school:
            student_info = f'{student.school.name} · {student_info}'

        title = doc.add_paragraph('학생 답안지', style='Title')
        title.alignment = WD_ALIGN_PARAGRAPH.CENTER
        title.paragraph_format.page_break_before = index > 0
        title.paragraph_format.keep_with_next = True
        title.paragraph_format.space_after = Pt(9)
        table = doc.add_table(rows=4, cols=4)
        table.autofit = False
        format_answer_sheet_table(table, (6, 8, 6, 8))
        for column, width in zip(table.columns, (33.5, 59.5, 33.5, 59.5)):
            column.width = Mm(width)
            for cell in column.cells:
                cell.width = column.width
        table.cell(0, 0).text = '응시 과목'
        table.cell(0, 1).text = activity.subject_name or activity.section
        table.cell(0, 2).text = '평가명'
        table.cell(0, 3).text = activity.title
        table.cell(1, 0).text = '응시자 정보'
        table.cell(1, 1).merge(table.cell(1, 3)).text = student_info
        table.cell(2, 0).text = '제출 상태'
        table.cell(2, 1).text = '제출 완료'
        table.cell(2, 2).text = '제출 일시'
        table.cell(2, 3).text = submitted_at
        table.cell(3, 0).text = '평가 문항'
        table.cell(3, 1).merge(table.cell(3, 3)).text = '\n'.join(row['question'].splitlines())
        for row_index, col_index in ((0, 0), (0, 2), (1, 0), (2, 0), (2, 2), (3, 0)):
            label = table.cell(row_index, col_index)
            shading = OxmlElement('w:shd')
            shading.set(qn('w:fill'), 'F5F6F7')
            label._tc.get_or_add_tcPr().append(shading)
            paragraph = label.paragraphs[0]
            paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
            paragraph.runs[0].bold = True

        answer_heading = doc.add_heading('작성한 답안', level=2)
        answer_heading.paragraph_format.space_before = Pt(16)
        answer_heading.paragraph_format.space_after = Pt(12)
        answer_heading.paragraph_format.keep_with_next = True
        question_number = 0
        for line in row['content'].splitlines():
            paragraph = doc.add_paragraph(style=answer_style)
            match = re.fullmatch(r'\s*\[([^\]]+)\]\s*', line)
            if match:
                question_number += 1
                paragraph.add_run(f'문항 {question_number}. {match[1].strip()}').bold = True
                paragraph.paragraph_format.keep_with_next = True
                paragraph.paragraph_format.space_after = Pt(4)
            else:
                paragraph.add_run(line)

    return doc


@login_required
@teacher_required
def export_answer_sheets_docx(request, activity_id):
    activity = get_object_or_404(Activity, id=activity_id, teacher=request.user)
    doc = build_answer_sheets_docx(activity, submitted_answer_rows(activity, request))
    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document')
    filename = f"답안지_목록_{activity.title}.docx"
    response['Content-Disposition'] = f"attachment; filename*=UTF-8''{quote(filename)}"
    doc.save(response)
    
    return response


@never_cache
@login_required
@teacher_required
@require_GET
def preview_answer_sheets_excel(request, activity_id):
    activity = get_object_or_404(Activity, id=activity_id, teacher=request.user)
    headers = answer_export_headers(activity)
    rows = submitted_answer_rows(activity, request)
    visible_items = [
        index for index, title in enumerate(headers[4:])
        if title or any(row['answer_items'][index].strip() for row in rows)
    ]
    return render(request, 'activities/preview_answers_excel.html', {
        'headers': headers[:4] + [headers[index + 4] for index in visible_items],
        'rows': [
            {**row, 'answer_items': [row['answer_items'][index] for index in visible_items]}
            for row in rows
        ],
    })


def render_answer_docx_as_pdf(document):
    with TemporaryDirectory(prefix='answer-preview-') as directory:
        workspace = Path(directory)
        source = workspace / 'answers.docx'
        document.save(source)
        subprocess.run(
            [
                os.environ.get('SOFFICE_EXECUTABLE', 'soffice'),
                f'-env:UserInstallation={(workspace / "profile").as_uri()}',
                '--headless', '--convert-to', 'pdf:writer_pdf_Export',
                '--outdir', directory, str(source),
            ],
            check=True, timeout=25, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        pdf = (workspace / 'answers.pdf').read_bytes()
        if not pdf.startswith(b'%PDF-'):
            raise OSError('Word preview renderer did not produce a PDF')
        return pdf


@never_cache
@login_required
@teacher_required
@require_GET
def preview_answer_sheets_docx(request, activity_id):
    activity = get_object_or_404(Activity, id=activity_id, teacher=request.user)
    rows = submitted_answer_rows(activity, request)
    if rows:
        try:
            pdf = render_answer_docx_as_pdf(build_answer_sheets_docx(activity, rows))
        except (OSError, subprocess.SubprocessError) as error:
            logger.warning('Word preview conversion failed: %s', type(error).__name__)
        else:
            return HttpResponse(pdf, content_type='application/pdf', headers={
                'Content-Disposition': 'inline; filename="answers-preview.pdf"',
            })

    return render(request, 'activities/print_answers.html', {
        'activity': activity,
        'rows': rows,
        'pdf_filename': activity.title,
        'preview_notice': 'Word 변환을 사용할 수 없어 공통 답안지로 표시합니다.' if rows else '',
    })

@login_required
@teacher_required
def print_answer_sheets(request, activity_id):
    activity = get_object_or_404(Activity, id=activity_id, teacher=request.user)
    rows = submitted_answer_rows(activity, request)
    class_labels = {f"{row['student'].grade}학년{row['student'].class_no}반" for row in rows}
    class_label = next(iter(class_labels)) if len(class_labels) == 1 else '전체학급'

    return render(request, 'activities/print_answers.html', {
        'activity': activity,
        'rows': rows,
        'pdf_filename': f'[{activity.title}] {class_label}',
    })
