import json

from django.test import TestCase
from django.urls import reverse

from accounts.models import CustomUser, Student
from .models import Activity


class ActivityYoutubeReferenceTests(TestCase):
    def test_teacher_can_save_and_remove_a_video_seen_in_a_closed_exam(self):
        teacher = CustomUser.objects.create_user(
            username='video-teacher', email='video-teacher@example.com',
            name='Teacher', role=CustomUser.Role.TEACHER, is_approved=True,
        )
        student_user = CustomUser.objects.create_user(
            username='video-student', email='video-student@example.com',
            name='Student', role=CustomUser.Role.STUDENT, is_approved=True,
        )
        student = Student.objects.create(
            teacher=teacher, email=student_user.email, name='Student', grade=2, class_no=6, number=1,
        )
        fields = {
            'section': 'Test', 'title': 'Video assessment', 'question': 'Reflect on the video.',
            'q1_title': 'Answer', 'exam_mode': 'CLOSED_LOCK',
            'selected_students_json': json.dumps([student.pk]),
        }
        reference = {'title': 'Class video', 'url': 'https://youtu.be/M7lc1UVf-VE?si=share'}
        self.client.force_login(teacher)
        endpoint = reverse('unified_create')
        response = self.client.post(endpoint, {
            **fields, 'youtube_references': json.dumps([{**reference, 'url': 'https://youtube.com.example.com/watch?v=M7lc1UVf-VE'}]),
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Activity.objects.filter(teacher=teacher).exists())
        response = self.client.post(endpoint, {**fields, 'youtube_references': json.dumps([reference])})
        self.assertEqual(response.status_code, 302)
        activity = Activity.objects.get(teacher=teacher)
        self.assertEqual(activity.youtube_references, [{
            'title': 'Class video', 'video_id': 'M7lc1UVf-VE',
            'url': 'https://www.youtube.com/watch?v=M7lc1UVf-VE',
        }])

        self.client.force_login(student_user)
        response = self.client.get(reverse('take_test', args=[activity.pk]))
        self.assertContains(response, 'data-youtube-video-id="M7lc1UVf-VE"')
        self.assertContains(response, 'Class video')
        self.assertContains(response, 'sandbox="allow-scripts allow-same-origin"')
        self.assertNotContains(response, activity.youtube_references[0]['url'])

        self.client.force_login(teacher)
        detail = self.client.get(reverse('activity_detail', args=[activity.pk]))
        self.assertContains(detail, 'data-detail-youtube-id="M7lc1UVf-VE"')
        self.assertContains(detail, 'Class video')
        self.assertContains(detail, '응시 시작')
        self.assertContains(detail, '감독 모드')
        self.assertContains(detail, '작성 분량')
        self.assertNotContains(detail, '수업 일시')
        update_url = reverse('unified_update', args=[activity.pk])
        self.assertContains(self.client.get(update_url), 'Class video')
        self.assertEqual(self.client.post(update_url, {**fields, 'youtube_references': '[]'}).status_code, 302)
        activity.refresh_from_db()
        self.assertEqual(activity.youtube_references, [])
