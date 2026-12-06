import json
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from docx import Document
from openpyxl import load_workbook

from accounts.models import Student
from .models import (
    Activity, Answer, AnswerSubmissionRevision, FeedbackResult, Question,
    submission_snapshot_content,
)


class SubmissionIntegrityTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.teacher = user_model.objects.create_user(
            username='teacher-integrity@example.com', email='teacher-integrity@example.com',
            password='test-pass', role='TEACHER', name='Teacher',
        )
        self.student_user = user_model.objects.create_user(
            username='student-integrity@example.com', email='student-integrity@example.com',
            password='test-pass', role='STUDENT', name='Student',
        )
        self.student = Student.objects.create(
            email=self.student_user.email, grade=2, class_no=6, number=23, name='Student',
        )
        self.activity = Activity.objects.create(
            teacher=self.teacher, subject_name='국어', section='글쓰기', title='주제',
            q1_title='첫 문항', q2_title='', q3_title='',
        )
        self.activity.target_students.add(self.student)
        self.question = Question.objects.create(activity=self.activity, content='문항')
        self.answer = Answer.objects.create(student=self.student, question=self.question)

    def test_bulk_downloads_use_final_submissions_and_apply_class_filter(self):
        self.question.content = '  문항 첫 줄\r\n\r\n 둘째 줄\n 셋째 줄  '
        self.question.save(update_fields=['content'])
        self.activity.q2_title = '두 번째 문항 내용'
        self.activity.q3_title = '세 번째 문항 내용'
        self.activity.save(update_fields=['q2_title', 'q3_title'])
        self.answer.ans_q1 = '제출 후 편집한 초안'
        self.answer.submitted_at = timezone.now()
        self.answer.save()
        AnswerSubmissionRevision.objects.create(
            answer=self.answer, version=1, submitted_at=self.answer.submitted_at,
            content_snapshot={'ans_q1': '최종 제출한 답안', 'ans_q2': '=두 번째 답안', 'ans_q3': '세 번째 답안'},
        )
        draft_student = Student.objects.create(grade=2, class_no=6, number=24, name='Draft student')
        other_student = Student.objects.create(grade=2, class_no=7, number=1, name='Other class')
        self.activity.target_students.add(draft_student, other_student)
        Answer.objects.create(student=draft_student, question=self.question, ans_q1='응시 중 초안')
        blank_student = Student.objects.create(grade=2, class_no=6, number=25, name='Blank student')
        self.activity.target_students.add(blank_student)
        Answer.objects.create(student=blank_student, question=self.question, submitted_at=timezone.now())
        Answer.objects.create(
            student=other_student, question=self.question,
            ans_q1='다른 반 답안', submitted_at=timezone.now(),
        )
        self.client.force_login(self.teacher)
        query = {'target': '2_6'}
        response = self.client.get(reverse('print_answer_sheets', args=[self.activity.pk]), query)
        self.assertContains(response, '최종 제출한 답안')
        self.assertContains(response, '<section class="print-page">', count=1)
        self.assertNotContains(response, '초안')
        self.assertNotContains(response, '다른 반 답안')
        self.assertContains(response, '<th scope="row">평가 문항</th>')

        response = self.client.get(reverse('submission_export_excel', args=[self.activity.pk]), query)
        sheet = load_workbook(BytesIO(response.content)).active
        self.assertEqual(list(sheet.values), [
            ('학년', '반', '번호', '이름', '[문항1] 첫 문항', '[문항2] 두 번째 문항 내용', '[문항3] 세 번째 문항 내용'),
            (2, 6, 23, 'Student', '최종 제출한 답안', '=두 번째 답안', '세 번째 답안'),
        ])
        self.assertEqual([sheet.column_dimensions[column].width for column in 'ABCDEFG'], [5, 5, 5, 8, 50, 50, 50])
        for cell in (*sheet[1], *sheet[2][:4]):
            self.assertEqual((cell.alignment.horizontal, cell.alignment.vertical), ('center', 'center'))
        for cell in sheet[2][4:]:
            self.assertEqual((cell.alignment.horizontal, cell.alignment.vertical), ('left', 'top'))
            self.assertTrue(cell.alignment.wrap_text)
            self.assertEqual(cell.data_type, 's')

        response = self.client.get(reverse('export_answer_sheets_docx', args=[self.activity.pk]), query)
        document = Document(BytesIO(response.content))
        self.assertEqual(len(document.tables), 1)
        self.assertEqual(document.tables[0].cell(2, 1).text, '제출 완료')
        self.assertEqual(document.tables[0].cell(3, 1).text, '  문항 첫 줄\n\n 둘째 줄\n 셋째 줄  ')
        answer_lines = [
            paragraph.text for paragraph in document.paragraphs if paragraph.style.name == 'Answer Box'
        ]
        self.assertIn('최종 제출한 답안', answer_lines)
        self.assertIn('세 번째 답안', answer_lines)

        response = self.client.get(reverse('print_answer_sheets', args=[self.activity.pk]))
        self.assertContains(response, '다른 반 답안')
        self.assertContains(response, '<section class="print-page">', count=2)

        response = self.client.get(
            reverse('print_answer_sheets', args=[self.activity.pk]), {'q': 'Draft student'},
        )
        self.assertContains(response, '다운로드할 제출 완료 답안이 없습니다.')
        self.assertNotContains(response, '<section class="print-page">')

    def test_excel_leaves_unconfigured_question_headers_blank(self):
        self.activity.q2_title = '  '
        self.activity.save(update_fields=['q2_title'])
        self.client.force_login(self.teacher)

        response = self.client.get(reverse('submission_export_excel', args=[self.activity.pk]))
        self.assertEqual(response.status_code, 200)
        sheet = load_workbook(BytesIO(response.content)).active
        self.assertEqual([cell.value for cell in sheet[1][4:]], ['[문항1] 첫 문항', None, None])

    def test_office_previews_use_filtered_submissions_and_require_activity_owner(self):
        self.answer.ans_q1 = '최종 답안 <예시>'
        self.answer.submitted_at = timezone.now()
        self.answer.save()
        excel_url = reverse('preview_answer_sheets_excel', args=[self.activity.pk])
        word_url = reverse('preview_answer_sheets_docx', args=[self.activity.pk])
        self.client.force_login(self.student_user)
        for url in (excel_url, word_url):
            self.assertEqual(self.client.get(url).status_code, 302)

        other_teacher = get_user_model().objects.create_user(
            username='preview-other-teacher@example.com', role='TEACHER',
        )
        self.client.force_login(other_teacher)
        for url in (excel_url, word_url):
            self.assertEqual(self.client.get(url).status_code, 404)

        self.client.force_login(self.teacher)
        response = self.client.get(excel_url, {'target': '2_6'})
        self.assertContains(response, '[문항1] 첫 문항')
        self.assertContains(response, '<th scope="col">', count=5)
        self.assertContains(response, '최종 답안 &lt;예시&gt;')
        self.assertIn('no-store', response['Cache-Control'])
        self.assertNotContains(self.client.get(excel_url, {'target': '2_7'}), '최종 답안')

        converter = 'activities.views.export_views.render_answer_docx_as_pdf'
        with patch(converter, return_value=b'%PDF-preview') as render_pdf:
            response = self.client.get(word_url, {'target': '2_6'})
            self.assertEqual(response.content, b'%PDF-preview')
            self.assertEqual(response['Content-Type'], 'application/pdf')
            self.assertTrue(response['Content-Disposition'].startswith('inline'))
            self.assertIn('no-store', response['Cache-Control'])
            document = render_pdf.call_args.args[0]
            self.assertIn('최종 답안 <예시>', [p.text for p in document.paragraphs])
            self.assertContains(self.client.get(word_url, {'target': '2_7'}), '다운로드할 제출 완료 답안이 없습니다.')
            render_pdf.assert_called_once()
        with patch(converter, side_effect=FileNotFoundError):
            self.assertContains(self.client.get(word_url), 'Word 변환을 사용할 수 없어 공통 답안지로 표시합니다.')

    def test_teacher_draft_preview_tracks_saved_answer_until_submission(self):
        preview_url = reverse('activity_draft_preview', args=[self.activity.pk, self.student.pk])
        save_url = reverse('save_answer_draft', args=[self.activity.pk])
        self.answer.activity_log = '응시 시작'
        self.answer.save(update_fields=['activity_log'])
        self.client.force_login(self.teacher)
        result = self.client.get(reverse('activity_result', args=[self.activity.pk]), {'show_all': '1'})
        self.assertContains(result, f'data-draft-preview-url="{preview_url}"')
        self.assertEqual(self.client.get(preview_url).json(), {
            'status': '응시 중', 'content': '', 'updated_at': None,
        })

        for reason, draft in [('MANUAL', '첫 초안'), ('PERIODIC', '자동저장된 초안')]:
            self.answer.refresh_from_db()
            self.client.force_login(self.student_user)
            saved = self.client.post(save_url, {
                'draft_save_reason': reason,
                'base_server_version': self.answer.updated_at.isoformat(),
                'ans_q1': draft,
            })
            self.assertEqual(saved.status_code, 200)
            self.client.force_login(self.teacher)
            preview = self.client.get(preview_url)
            self.assertIn('no-store', preview['Cache-Control'])
            self.assertEqual(preview.json(), {
                'status': '응시 중', 'content': draft, 'updated_at': saved.json()['server_version'],
            })

        self.answer.submitted_at = timezone.now()
        self.answer.save(update_fields=['submitted_at'])
        self.assertEqual(self.client.get(preview_url).json(), {'status': '제출 완료'})

    def test_draft_preview_requires_activity_owner_and_target_student(self):
        self.answer.ans_q1 = '저장된 초안'
        self.answer.save(update_fields=['ans_q1'])
        preview_url = reverse('activity_draft_preview', args=[self.activity.pk, self.student.pk])
        self.client.force_login(self.student_user)
        self.assertEqual(self.client.get(preview_url).status_code, 302)

        other_teacher = get_user_model().objects.create_user(
            username='other-teacher@example.com', role='TEACHER',
        )
        self.client.force_login(other_teacher)
        self.assertEqual(self.client.get(preview_url).status_code, 404)

        other_student = Student.objects.create(grade=2, class_no=6, number=24, name='Other')
        self.activity.target_students.set([other_student])
        self.client.force_login(self.teacher)
        self.assertEqual(self.client.get(preview_url).status_code, 404)

    def test_back_button_security_log_does_not_submit_blank_answer(self):
        self.client.force_login(self.student_user)
        response = self.client.post(
            reverse('log_activity'),
            data=json.dumps({'answer_id': self.answer.id, 'type': 'BACK_BUTTON'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.answer.refresh_from_db()
        self.assertIsNone(self.answer.submitted_at)
        self.assertFalse(self.answer.submission_revisions.exists())
        self.assertIn('뒤로가기', self.answer.activity_log)

    def test_blank_submission_and_later_draft_are_distinguished(self):
        self.answer.submitted_at = timezone.now()
        self.answer.ans_q1 = '나중에 임시 저장한 답안'
        self.answer.save()
        AnswerSubmissionRevision.objects.create(
            answer=self.answer, version=1, submitted_at=self.answer.submitted_at,
            content_snapshot={'ans_q1': '', 'ans_q2': '', 'ans_q3': '', 'notebook_pages': []},
        )
        self.client.force_login(self.teacher)
        response = self.client.get(reverse('answer_detail', args=[self.answer.id]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '제출 시점에 저장된 답안이 없습니다.')
        self.assertContains(response, '제출 이후 임시 저장된 내용')
        self.assertContains(response, '나중에 임시 저장한 답안')
        self.assertEqual(response.context['submitted_content'], '')

    def test_blank_notebook_page_does_not_hide_written_answer(self):
        snapshot = {
            'ans_q1': '제출한 글', 'ans_q2': '', 'ans_q3': '',
            'notebook_pages': [''],
        }
        self.assertEqual(submission_snapshot_content(snapshot, self.activity), '제출한 글')

    def test_feedback_cannot_attach_unsubmitted_draft_to_blank_revision(self):
        self.answer.submitted_at = timezone.now()
        self.answer.ans_q1 = '임시 저장한 답안'
        self.answer.save()
        AnswerSubmissionRevision.objects.create(
            answer=self.answer, version=1, submitted_at=self.answer.submitted_at,
            content_snapshot={'ans_q1': '', 'ans_q2': '', 'ans_q3': '', 'notebook_pages': []},
        )
        self.client.force_login(self.teacher)
        response = self.client.post(
            reverse('save_feedback_result', args=[self.answer.id]),
            data=json.dumps({'feedback_content': '피드백', 'task_type': 'feedback'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 409)
        self.assertFalse(FeedbackResult.objects.exists())

    @patch('activities.views.ai_views.get_monthly_ai_budget_status', return_value=None)
    def test_ai_draft_rejects_unsubmitted_answer_before_model_call(self, _budget):
        self.answer.submitted_at = timezone.now()
        self.answer.ans_q1 = '임시 저장한 답안'
        self.answer.save()
        AnswerSubmissionRevision.objects.create(
            answer=self.answer, version=1, submitted_at=self.answer.submitted_at,
            content_snapshot={'ans_q1': '', 'ans_q2': '', 'ans_q3': '', 'notebook_pages': []},
        )
        self.client.force_login(self.teacher)
        response = self.client.post(
            reverse('api_process_db_row'),
            data=json.dumps({
                'answer_id': self.answer.id,
                'task_type': 'feedback',
                'persist_feedback_session': True,
            }),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 409)
