from datetime import timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import CustomUser, Student
from .models import Activity, Answer, ProctorSession, ProctorSnapshot, Question
from .views.exam_views import open_proctor_capture_session
from .proctor_lifecycle import CAPTURE_LIMIT


class ActivityTeacherPauseTests(TestCase):
    def setUp(self):
        self.teacher = CustomUser.objects.create_user(
            username='pause-teacher', email='pause-teacher@example.com',
            password='test-password', name='담당 교사', role=CustomUser.Role.TEACHER,
            is_approved=True,
        )
        self.student_user = CustomUser.objects.create_user(
            username='pause-student', email='pause-student@example.com',
            password='test-password', name='학생', role=CustomUser.Role.STUDENT,
            is_approved=True,
        )
        self.student = Student.objects.create(
            teacher=self.teacher, grade=2, class_no=1, number=1,
            name='학생', email=self.student_user.email,
        )
        now = timezone.now()
        self.activity = Activity.objects.create(
            teacher=self.teacher, subject_name='국어', section='쓰기', title='일시중지 테스트',
            start_time=now - timedelta(minutes=10), deadline=now + timedelta(minutes=50),
            is_active=True, proctor_mode=True, allow_edit_after_submission=False,
        )
        self.activity.target_students.add(self.student)
        self.toggle_url = reverse('toggle_activity_status', args=[self.activity.id])

    def test_retried_submission_does_not_change_answer_or_log(self):
        self.client.force_login(self.student_user)
        url = reverse('take_test', args=[self.activity.id])
        token = 'f836cee9-556d-4766-b86b-8de28771b76f'
        data = {'submission_token': token, 'is_submit': 'true', 'ans_q1': 'saved answer'}
        self.assertEqual(self.client.get(url, {'submission_token': token}).json()['status'], 'pending')
        self.assertEqual(self.client.post(url, data).json()['status'], 'submitted')
        saved = Answer.objects.get(student=self.student, question__activity=self.activity)
        original_log = saved.activity_log
        original_submission_time = saved.submitted_at
        self.assertEqual(self.client.post(url, {**data, 'ans_q1': 'changed retry'}).json()['status'], 'submitted')
        self.assertEqual(self.client.get(url, {'submission_token': token}).json()['status'], 'submitted')
        saved.refresh_from_db()
        self.assertEqual(saved.ans_q1, 'saved answer')
        self.assertEqual(saved.submission_receipts.count(), 1)
        self.assertEqual(saved.submission_revisions.count(), 1)
        self.assertEqual(saved.activity_log, original_log)
        self.assertEqual(saved.submitted_at, original_submission_time)

    def test_minimum_submission_length_uses_saved_answer(self):
        self.activity.limit_type = 'RANGE'
        self.activity.min_length = 500
        self.activity.save(update_fields=['limit_type', 'min_length'])
        self.client.force_login(self.student_user)
        url = reverse('take_test', args=[self.activity.id])
        for flag in ('is_submit', 'is_exit'):
            with self.subTest(flag=flag):
                response = self.client.post(
                    url, {flag: 'true', 'ans_q1': '  ' + '가' * 499 + '\n '},
                    HTTP_X_REQUESTED_WITH='XMLHttpRequest',
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()['message'], '최소 500자 이상 작성해야 합니다.')
                self.assertFalse(Answer.objects.filter(
                    student=self.student, question__activity=self.activity, submitted_at__isnull=False,
                ).exists())

        text = '가' * 249 + ' ' + '나' * 250
        response = self.client.post(
            url, {'is_submit': 'true', 'submission_token': '4e782ce8-0990-470a-b70d-232d55a355f6',
                  'ans_q1': '  ' + text + '\n '}, HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(response.json()['status'], 'submitted')
        saved = Answer.objects.get(student=self.student, question__activity=self.activity)
        self.assertEqual(saved.ans_q1, text)
        self.assertEqual(saved.submission_revisions.get().content_snapshot['ans_q1'], text)

    def test_pause_persists_through_schedule_sync_and_rejects_student_writes(self):
        token = open_proctor_capture_session(self.activity, self.student)
        self.client.force_login(self.teacher)
        response = self.client.post(self.toggle_url, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['is_paused'])
        self.activity.refresh_from_db()
        self.assertTrue(self.activity.is_paused)
        self.assertFalse(self.activity.is_attainable)
        self.assertFalse(self.activity.allow_edit_after_submission)
        session = ProctorSession.objects.get(activity=self.activity)
        self.assertEqual(session.capture_token, '')
        self.assertEqual(session.status, ProctorSession.Status.ENDED)

        Activity.sync_scheduled_states(Activity.objects.filter(pk=self.activity.pk))
        self.activity.refresh_from_db()
        self.assertTrue(self.activity.is_active)
        self.assertTrue(self.activity.is_paused)

        self.client.force_login(self.student_user)
        self.assertEqual(self.client.get(reverse('take_test', args=[self.activity.id])).status_code, 302)
        self.assertEqual(self.client.post(reverse('save_answer_draft', args=[self.activity.id])).status_code, 403)
        self.assertEqual(self.client.post(
            reverse('upload_proctor_snapshot', args=[self.activity.id]) + f'?capture_token={token}',
            {'snapshot': SimpleUploadedFile('screen.jpg', b'jpeg-data', content_type='image/jpeg')},
        ).status_code, 410)

    def test_resume_preserves_original_deadline_and_edit_policy(self):
        deadline = self.activity.deadline
        self.client.force_login(self.teacher)
        self.client.post(self.toggle_url)
        response = self.client.post(self.toggle_url, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertFalse(response.json()['is_paused'])
        self.activity.refresh_from_db()
        self.assertEqual(self.activity.deadline, deadline)
        self.assertFalse(self.activity.allow_edit_after_submission)
        self.assertTrue(self.activity.is_attainable)

    def test_toggle_requires_post_and_owner(self):
        self.client.force_login(self.teacher)
        self.assertEqual(self.client.get(self.toggle_url).status_code, 405)
        other_teacher = CustomUser.objects.create_user(
            username='other-teacher', email='other-teacher@example.com',
            password='test-password', name='다른 교사', role=CustomUser.Role.TEACHER,
            is_approved=True,
        )
        self.client.force_login(other_teacher)
        self.assertEqual(self.client.post(self.toggle_url).status_code, 404)

    def test_expired_activity_can_be_force_opened_and_closed_again(self):
        self.activity.deadline = timezone.now() - timedelta(minutes=1)
        original_deadline = self.activity.deadline
        self.activity.is_active = False
        self.activity.save(update_fields=['deadline', 'is_active'])
        self.client.force_login(self.teacher)
        response = self.client.post(self.toggle_url, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(response.json()['status_code'], 'FORCE_OPEN')
        self.assertTrue(response.json()['is_attainable'])
        self.activity.refresh_from_db()
        self.assertEqual(self.activity.deadline, original_deadline)
        self.assertTrue(self.activity.is_force_open)
        self.client.force_login(self.student_user)
        self.assertEqual(self.client.get(reverse('take_test', args=[self.activity.id])).status_code, 200)
        self.client.force_login(self.teacher)
        response = self.client.post(self.toggle_url, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertFalse(response.json()['is_attainable'])
        self.assertTrue(response.json()['is_paused'])

    def test_early_close_blocks_until_teacher_reopens(self):
        self.client.force_login(self.teacher)
        self.client.post(self.toggle_url)
        self.activity.refresh_from_db()
        self.assertFalse(self.activity.is_attainable)
        self.client.post(self.toggle_url)
        self.activity.refresh_from_db()
        self.assertTrue(self.activity.is_attainable)
        self.assertFalse(self.activity.is_force_open)

    def test_monitor_stop_does_not_close_exam_and_restart_allows_new_lease(self):
        token = open_proctor_capture_session(self.activity, self.student)
        self.client.force_login(self.teacher)
        response = self.client.post(reverse('proctor_capture_toggle', args=[self.activity.id]))
        self.assertFalse(response.json()['capture_enabled'])
        self.activity.refresh_from_db()
        self.assertTrue(self.activity.is_attainable)
        self.assertEqual(ProctorSession.objects.get(activity=self.activity).capture_token, '')
        self.client.force_login(self.student_user)
        self.assertEqual(self.client.post(
            reverse('upload_proctor_snapshot', args=[self.activity.id]) + f'?capture_token={token}',
            {'snapshot': SimpleUploadedFile('screen.jpg', b'jpeg-data', content_type='image/jpeg')},
        ).status_code, 410)
        self.client.force_login(self.teacher)
        response = self.client.post(reverse('proctor_capture_toggle', args=[self.activity.id]))
        self.assertTrue(response.json()['capture_enabled'])
        self.activity.refresh_from_db()
        self.assertTrue(open_proctor_capture_session(self.activity, self.student))

    def test_teacher_logout_ends_monitoring_without_closing_exam(self):
        open_proctor_capture_session(self.activity, self.student)
        self.client.force_login(self.teacher)
        self.client.get(reverse('logout'))
        self.activity.refresh_from_db()
        self.assertFalse(self.activity.proctor_capture_enabled)
        self.assertTrue(self.activity.is_attainable)
        self.assertEqual(ProctorSession.objects.get(activity=self.activity).status, ProctorSession.Status.ENDED)

    def test_capture_ends_50_minutes_after_student_started(self):
        token = open_proctor_capture_session(self.activity, self.student)
        session = ProctorSession.objects.get(activity=self.activity)
        session.started_at = timezone.now() - CAPTURE_LIMIT - timedelta(seconds=1)
        session.save(update_fields=['started_at'])
        self.client.force_login(self.student_user)
        response = self.client.post(
            reverse('upload_proctor_snapshot', args=[self.activity.id]) + f'?capture_token={token}',
            {'snapshot': SimpleUploadedFile('screen.jpg', b'jpeg-data', content_type='image/jpeg')},
        )
        self.assertEqual(response.status_code, 410)
        session.refresh_from_db()
        self.assertEqual(session.status, ProctorSession.Status.ENDED)
        self.assertEqual(session.capture_token, '')

    def test_monitor_feed_hides_last_image_after_submission(self):
        snapshot = ProctorSnapshot.objects.create(
            activity=self.activity, student=self.student, image='proctor_snapshots/test.jpg',
        )
        answer = Answer.objects.create(
            student=self.student,
            question=Question.objects.create(activity=self.activity, content='문항'),
            submitted_at=timezone.now(),
        )
        self.client.force_login(self.teacher)
        row = self.client.get(reverse('proctor_feed', args=[self.activity.id])).json()['students'][0]
        self.assertEqual(row['connection_state'], 'SUBMITTED')
        self.assertIsNone(row['snapshot_id'])
        self.assertIsNone(row['image_url'])
        self.assertTrue(ProctorSnapshot.objects.filter(pk=snapshot.pk).exists())

    def test_monitor_feed_hides_all_images_after_capture_stops_or_exam_closes(self):
        ProctorSnapshot.objects.create(
            activity=self.activity, student=self.student, image='proctor_snapshots/test.jpg',
        )
        self.client.force_login(self.teacher)
        self.client.post(reverse('proctor_capture_toggle', args=[self.activity.id]))
        feed = self.client.get(reverse('proctor_feed', args=[self.activity.id])).json()
        self.assertFalse(feed['capture_enabled'])
        self.assertTrue(feed['activity_open'])
        self.assertIsNone(feed['students'][0]['snapshot_id'])

        self.activity.deadline = timezone.now() - timedelta(seconds=1)
        self.activity.save(update_fields=['deadline'])
        feed = self.client.get(reverse('proctor_feed', args=[self.activity.id])).json()
        self.assertFalse(feed['activity_open'])
        self.assertIsNone(feed['students'][0]['image_url'])
