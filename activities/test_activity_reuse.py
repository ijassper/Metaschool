import json
from datetime import timedelta
from tempfile import TemporaryDirectory

from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from django.http import Http404
from django.test import RequestFactory, TestCase

from accounts.models import CustomUser
from .models import Activity, ActivityFile
from .views.manage_views import unified_create


class ActivityReuseTests(TestCase):
    def setUp(self):
        self.teacher = CustomUser.objects.create(username='a', email='a@example.org', role='TEACHER')
        self.params = {'category': 'CREATIVE', 'sub': '학급/학년특색활동'}
        self.fields = dict(teacher=self.teacher, category='CREATIVE', sub_category=self.params['sub'],
                           section='독서', title='서평', question='책을 소개하세요.')

    def get_form(self, **params):
        request = RequestFactory().get('/create/', {**self.params, **params})
        request.user = self.teacher
        return unified_create(request)

    def test_picker_labels(self):
        response = self.get_form()
        self.assertContains(response, 'id="reuseActivityModal"', count=1)
        self.assertContains(response, '학급/학년특색활동명')
        self.assertContains(response, '세부 주제')

    def test_scope_and_fields(self):
        other = CustomUser.objects.create(username='b', email='b@example.org')
        source = Activity.objects.create(**self.fields, limit_type='RANGE', min_length=100)
        for change in [{'teacher': other}, {'category': 'ESSAY'}, {'sub_category': '학교주도활동'}]:
            excluded = Activity.objects.create(**{**self.fields, **change})
            with self.assertRaises(Http404):
                self.get_form(reuse=excluded.pk)
        self.assertEqual(json.loads(self.get_form(reuse='').content)['items'], [
            {'id': source.pk, 'section': '독서', 'title': '서평'},
        ])
        data = json.loads(self.get_form(reuse=source.pk).content)
        self.assertEqual(data['question'], source.question)
        self.assertEqual(data['min_len'], 100)
        self.assertEqual(data['max_len'], '')
        self.assertFalse({'id', 'selected_students_json'} & data.keys())

    def create_copy(self, expected_status=302, **changes):
        post = dict(section='독서', title='서평', question='책 소개', q1_title='목표')
        post.update(changes)
        request = RequestFactory().post('/create/?category=CREATIVE&sub=학급/학년특색활동', post)
        request.GET = self.params
        request.user = self.teacher
        request.session = {}
        request._messages = FallbackStorage(request)
        response = unified_create(request)
        self.assertEqual(response.status_code, expected_status)
        if expected_status != 302:
            return
        return Activity.objects.latest('pk')

    def test_numbering(self):
        self.assertEqual(self.create_copy().title, '서평')
        self.assertEqual(self.create_copy().title, '서평-1')
        self.assertEqual(self.create_copy().title, '서평-2')
        self.assertEqual(self.create_copy(section='다른 활동').title, '서평')
        self.assertEqual(self.create_copy(title='다른 주제').title, '다른 주제')

    def test_schedule_and_reference_copy(self):
        start = timezone.now().replace(second=0, microsecond=0) - timedelta(days=10)
        with TemporaryDirectory() as folder, self.settings(MEDIA_ROOT=folder):
            source = Activity.objects.create(**self.fields, start_time=start,
                deadline=start + timedelta(days=2), reference_material='참고 글')
            original = ActivityFile.objects.create(activity=source,
                file=SimpleUploadedFile('example.txt', b'reference'))
            data = json.loads(self.get_form(reuse=source.pk).content)
            self.assertEqual(data['reuse_files'], [{'id': str(original.pk), 'name': 'example.txt'}])
            copied = self.create_copy(reuse_source=data['reuse_source'], reuse_files=[str(original.pk)],
                start_time=data['start_time'], deadline=data['deadline'],
                reference_material=data['reference_material'])
            self.assertEqual(copied.start_time, start)
            self.assertEqual(copied.deadline, source.deadline)
            self.assertEqual(copied.reference_material, '참고 글')
            file = copied.files.get().file
            self.assertNotEqual(file.name, original.file.name)
            with file.open() as stream:
                self.assertEqual(stream.read(), b'reference')

    def test_rejects_another_teachers_file(self):
        other = CustomUser.objects.create(username='b', email='b@example.org')
        source = Activity.objects.create(**{**self.fields, 'teacher': other})
        file = ActivityFile.objects.create(activity=source, file='private.txt')
        self.create_copy(expected_status=200, reuse_source=source.pk, reuse_files=[str(file.pk)])
        self.assertFalse(Activity.objects.filter(teacher=self.teacher).exists())
