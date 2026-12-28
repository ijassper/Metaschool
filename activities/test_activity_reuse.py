import json

from django.http import Http404
from django.test import RequestFactory, TestCase

from accounts.models import CustomUser
from .models import Activity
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
        self.assertFalse({'id', 'deadline', 'start_time', 'selected_students_json'} & data.keys())
