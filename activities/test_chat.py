import json
from datetime import timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import CustomUser, Student
from .models import Activity
from .views.chat_views import chat_settings, parse_chat, save_chat


class ActivityChatTests(TestCase):
    def setUp(self):
        self.teacher = CustomUser.objects.create(username='teacher', email='teacher@example.org', role='TEACHER')
        self.users = [CustomUser.objects.create(username=str(n), email=f'{n}@example.org', role='STUDENT')
                      for n in range(3)]
        self.students = [Student.objects.create(teacher=self.teacher, email=u.email, name=f'학생{i}',
                         grade=1, class_no=2, number=i) for i, u in enumerate(self.users, 1)]
        self.ids = [str(s.pk) for s in self.students]
        self.client.force_login(self.teacher)
        self.activity = Activity.objects.create(teacher=self.teacher, title='토론', section='국어',
            sub_category='과목별 수행평가', deadline=timezone.now()+timedelta(days=1), is_active=True)
        self.activity.target_students.set(self.students)

    def data(self, mode='direct', files=False, assignments=(1, 1, 1)):
        return {'chat_settings': json.dumps({'mode': mode, 'files': files,
                'members': dict(zip(self.ids, assignments))}),
                'selected_students_json': json.dumps(self.ids),
                'section': '국어', 'title': '질문', 'q1_title': '항목', 'question': '나의 생각'}

    def setup_room(self, *args, **kwargs):
        save_chat(self.activity, parse_chat(self.data(*args, **kwargs), self.teacher))
        self.room = self.activity.chat_rooms.get(archived=False, members=self.students[0])
        self.url = reverse('chat_messages', args=[self.room.pk])

    def test_result_chat_counts_only_student_posts_across_rooms(self):
        self.setup_room()
        self.room.messages.create(author=self.users[0], body='old')
        save_chat(self.activity, parse_chat(self.data(mode='group'), self.teacher))
        group = self.activity.chat_rooms.get(archived=False)
        for user in [self.teacher, self.users[0], self.users[1], self.users[1], self.users[1]]:
            group.messages.create(author=user, body='hello')
        group.teacher_read_id = group.messages.last().pk
        group.save()
        page = self.client.get(reverse('activity_result', args=[self.activity.pk]), {'show_all': 1})
        self.assertEqual([item['chat']['count'] for item in page.context['submission_list']], [2, 3, 0])
        self.assertContains(page, f'popup=1&amp;room={group.pk}', count=3)
        self.assertContains(page, '학생이 보낸 전체 메시지 수')

    def test_room_queue_open_wait_read_and_revisit(self):
        self.setup_room()
        a, b, c = [self.activity.chat_rooms.get(members=s) for s in self.students]

        def queue():
            response = self.client.get(reverse('chat_unread'), {'activity': self.activity.pk, 'queue': 1})
            return [(r['id'], r['opened'], r['count']) for r in response.json()['rooms']]

        def visit(room, cursor=0):
            response = self.client.post(reverse('chat_read', args=[room.pk, cursor]))
            self.assertEqual(response.status_code, 204)

        visit(b)
        self.assertEqual(queue(), [(a.pk, False, 0), (b.pk, False, 0), (c.pk, False, 0)])
        self.client.force_login(self.users[2])
        visit(c)
        self.client.force_login(self.teacher)
        self.assertEqual(queue()[0], (c.pk, True, 0))
        first = b.messages.create(author=self.users[1], body='first')
        second = a.messages.create(author=self.users[0], body='second')
        third = b.messages.create(author=self.users[1], body='third')
        self.assertEqual(queue(), [(b.pk, True, 2), (a.pk, True, 1), (c.pk, True, 0)])
        visit(b, first.pk)
        self.assertEqual(queue()[:2], [(a.pk, True, 1), (b.pk, True, 1)])
        visit(b, third.pk)
        visit(a, second.pk)
        self.assertEqual([r[0] for r in queue()], [c.pk, b.pk, a.pk])
        visit(c)
        self.assertEqual([r[0] for r in queue()], [b.pk, a.pk, c.pk])
        b.messages.create(author=self.teacher, body='reply')
        c.messages.create(author=self.users[2], body='again')
        self.assertEqual(queue()[0], (c.pk, True, 1))

    def test_teacher_badges_and_room_cursor(self):
        self.setup_room()
        other = self.activity.chat_rooms.exclude(pk=self.room.pk).first()
        def post(room, user):
            return room.messages.create(author=user, author_label=user.username, body='질문')
        first = post(self.room, self.users[0])
        post(self.room, self.teacher)
        last = post(self.room, self.users[0])
        separate = post(other, self.users[1])
        counts = reverse('chat_unread')
        query = {'category':self.activity.category, 'sub':self.activity.sub_category}
        page = self.client.get(reverse('unified_list'), query)
        self.assertContains(page, 'ingrid-chat')
        self.assertLess(page.content.index('>채팅</th>'.encode()), page.content.index('>응시 유형</th>'.encode()))
        popup = self.client.get(reverse('chat_history', args=[self.activity.pk]), {'popup': 1})
        self.assertContains(popup, '<aside id="roomPicker"')
        self.assertContains(popup, '<section id="conversation"')
        self.assertNotContains(popup, '<details')
        self.assertContains(popup, 'aria-keyshortcuts="Control+Enter"')
        self.assertContains(popup, '(Ctrl+Enter)')
        self.assertEqual(self.client.get(counts, query).json(), {str(self.activity.pk):3})
        def read(msg):
            return reverse('chat_read', args=[self.room.pk, msg.pk])
        self.assertEqual(self.client.get(read(first)).status_code, 405)
        self.assertEqual(self.client.post(read(separate)).status_code, 404)
        self.assertEqual(self.client.post(read(first)).status_code, 204)
        self.assertEqual(self.client.get(counts, {'activity':self.activity.pk}).json(),
                         {str(self.room.pk):1, str(other.pk):1})
        self.client.post(read(last))
        self.client.post(read(first))
        self.assertEqual(self.client.get(counts, query).json(), {str(self.activity.pk):1})
        self.client.force_login(CustomUser.objects.create(username='other', email='other@example.org', role='TEACHER'))
        self.assertEqual(self.client.get(counts, query).json(), {})
        self.assertEqual(self.client.post(read(last)).status_code, 404)

    def test_student_unread_is_personal(self):
        self.setup_room('group', True, (1, 1, 2))
        counts = reverse('student_unread', args=[self.room.pk])
        for user in [self.teacher, self.users[0], self.users[1]]:
            self.client.force_login(user)
            self.assertEqual(self.client.post(self.url, {'body':'대화'}).status_code, 200)
        first, own, last = self.room.messages.order_by('pk')
        def read(message):
            return self.client.post(reverse('chat_read', args=[self.room.pk, message.pk]))
        self.client.force_login(self.users[0])
        self.assertEqual(self.client.get(counts).json()['count'], 2)
        self.assertEqual(read(first).status_code, 204)
        self.assertEqual(self.client.get(counts).json()['count'], 1)
        read(last)
        read(first)
        self.assertEqual(self.client.get(counts).json()['count'], 0)
        self.client.force_login(self.users[1])
        self.assertEqual(self.client.get(counts).json()['count'], 2)
        self.client.force_login(self.users[2])
        self.assertEqual(self.client.get(counts).status_code, 404)
        self.assertEqual(read(last).status_code, 404)
        self.room.refresh_from_db()
        self.assertEqual(self.room.teacher_read_id, 0)

    def test_private_thumbnail(self):
        from io import BytesIO
        from PIL import Image
        self.setup_room('group', True, (1, 1, 2))
        data = BytesIO()
        Image.new('RGBA', (800, 600), 'blue').save(data, 'PNG')
        self.client.force_login(self.users[0])
        upload = SimpleUploadedFile('sample.PNG', data.getvalue())
        self.assertEqual(self.client.post(self.url, {'file':upload, 'body':'사진'}).status_code, 200)
        link = self.client.get(self.url).json()['messages'][0]['url']
        self.client.force_login(self.users[1])
        response = self.client.get(link, {'thumbnail':'1'})
        self.assertEqual(response['Content-Type'], 'image/jpeg')
        self.assertEqual(Image.open(BytesIO(response.content)).size, (400, 300))
        self.assertEqual(self.client.get(link).content, data.getvalue())
        self.client.force_login(self.users[2])
        self.assertEqual(self.client.get(link, {'thumbnail':'1'}).status_code, 404)

    def test_create_and_edit(self):
        url = reverse('unified_create')
        self.assertContains(self.client.get(url), 'id="chatModes"', count=1)
        response = self.client.post(url, self.data())
        self.assertEqual(response.status_code, 302)
        activity = Activity.objects.get(title='질문')
        self.assertEqual(activity.chat_rooms.count(), 3)
        self.assertEqual(chat_settings(activity)['members'], dict.fromkeys(self.ids, 1))
        edit = reverse('unified_update', args=[activity.pk])
        self.assertContains(self.client.get(edit), 'chatInitial')
        self.assertEqual(self.client.post(edit, self.data('group', True, (1, 1, 2))).status_code, 302)
        self.assertEqual(activity.chat_rooms.filter(archived=False).count(), 2)
        self.assertEqual(activity.chat_rooms.filter(archived=True).count(), 3)
        self.assertContains(self.client.get(reverse('chat_history', args=[activity.pk])), '1모둠')
        self.assertContains(self.client.get(reverse('activity_detail', args=[activity.pk])), '채팅 · 기록')

    def test_direct_private_and_history(self):
        self.setup_room()
        self.client.force_login(self.users[0])
        self.assertEqual(self.client.post(self.url, {'body': '질문입니다'}).status_code, 200)
        self.client.force_login(self.users[1])
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.post(self.url, {'body': '다른 방'}).status_code, 404)
        self.client.force_login(self.teacher)
        msg = self.client.get(self.url).json()['messages'][0]
        self.assertEqual(msg['body'], '질문입니다')
        self.assertEqual(self.client.get(self.url, {'after':msg['id']}).json()['messages'], [])
        self.assertEqual(self.client.post(self.url, {'body':'답변'}).status_code, 200)
        save_chat(self.activity, [])
        self.assertEqual(len(self.client.get(self.url).json()['messages']), 2)
        self.assertEqual(self.client.post(self.url, {'body':'추가'}).status_code, 403)
        self.client.force_login(self.users[0])
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_group_privacy_and_files(self):
        self.setup_room('group', True, (1, 1, 2))
        self.client.force_login(self.users[0])
        self.assertEqual(self.client.post(self.url, {'file':SimpleUploadedFile('x.pdf', b'bad')}).status_code, 400)
        self.assertEqual(self.client.post(self.url, {'file':SimpleUploadedFile('note.pdf', b'%PDF-1.4')}).status_code, 200)
        self.client.force_login(self.users[1])
        link = self.client.get(self.url).json()['messages'][0]['url']
        self.assertEqual(self.client.get(link).content, b'%PDF-1.4')
        self.client.force_login(self.users[2])
        self.assertEqual(self.client.get(link).status_code, 404)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.setup_room('group', True, (1, 1, 1))
        self.assertEqual(self.client.get(self.url).json()['messages'], [])
        self.assertEqual(self.client.get(link).status_code, 404)

    def test_deadline_and_upload_policy(self):
        self.setup_room()
        self.client.force_login(self.users[0])
        file = SimpleUploadedFile('note.pdf', b'%PDF-1.4')
        self.assertEqual(self.client.post(self.url, {'file': file}).status_code, 403)
        self.activity.deadline = timezone.now() - timedelta(seconds=1)
        self.activity.is_force_open = True
        self.activity.allow_edit_after_submission = False
        self.activity.save()
        for user in [self.users[0], self.teacher]:
            self.client.force_login(user)
            self.assertTrue(self.client.get(self.url).json()['closed'])
            self.assertEqual(self.client.post(self.url, {'body': '마감 후'}).status_code, 403)
        self.assertFalse(self.room.messages.exists())

    def test_invalid_roster_and_removed_student(self):
        data = self.data()
        data['selected_students_json'] = json.dumps(self.ids[:1])
        with self.assertRaises(ValueError):
            parse_chat(data, self.teacher)
        self.setup_room()
        self.activity.target_students.remove(self.students[0])
        self.client.force_login(self.users[0])
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_student_panel_and_teacher_export(self):
        self.setup_room()
        self.client.force_login(self.users[0])
        self.assertContains(self.client.get(reverse('take_test', args=[self.activity.pk])),
                            'id="studentActivityChat"', count=1)
        self.client.post(self.url, {'body': '모둠 의견'})
        self.assertEqual(self.client.get(self.url, {'download': 'txt'}).status_code, 404)
        self.client.force_login(self.teacher)
        response = self.client.get(self.url, {'download': 'txt'})
        self.assertContains(response, '모둠 의견')
        self.assertIn('attachment', response['Content-Disposition'])

    def test_unselected_student_and_other_teacher(self):
        self.setup_room('direct', False, (1,))
        self.client.force_login(self.users[1])
        page = self.client.get(reverse('take_test', args=[self.activity.pk]))
        self.assertNotContains(page, 'id="studentActivityChat"')
        self.assertNotContains(page, '채팅참여')
        other = CustomUser.objects.create(username='other', email='other@example.org', role='TEACHER')
        self.client.force_login(other)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.get(reverse('chat_history', args=[self.activity.pk])).status_code, 404)

    def limit_plan(self, limit, mode='group'):
        post = self.data(mode, files=True)
        post['chat_settings'] = json.dumps({**json.loads(post['chat_settings']), 'limit': limit})
        return parse_chat(post, self.teacher)

    def test_limit_validation_and_defaults(self):
        self.setup_room()
        self.assertIsNone(chat_settings(self.activity)['limit'])
        for value in (0, -1, 1000, True, '3', 1.5):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, '1~999'):
                self.limit_plan(value)
        save_chat(self.activity, self.limit_plan(999, 'direct'))
        self.assertEqual(chat_settings(self.activity)['limit'], 999)
        self.assertEqual(self.activity.chat_rooms.filter(student_message_limit=999).count(), 3)

    def test_group_allowance_is_per_student_and_teacher_exempt(self):
        save_chat(self.activity, self.limit_plan(1))
        room = self.activity.chat_rooms.get()
        url = reverse('chat_messages', args=[room.pk])
        for user in self.users[:2]:
            self.client.force_login(user)
            self.assertEqual(self.client.get(url).json()['remaining'], 1)
            self.assertEqual(self.client.post(url, {'body': '  '}).status_code, 400)
            upload = SimpleUploadedFile('example.pdf', b'%PDF-1.4')
            self.assertEqual(self.client.post(url, {'file': upload}).status_code, 200)
            self.assertEqual(self.client.post(url, {'body': '초과'}).status_code, 403)
            data = self.client.get(url).json()
            self.assertEqual(data['remaining'], 0)
            self.assertTrue(data['messages'])
        self.client.force_login(self.teacher)
        self.assertIsNone(self.client.get(url).json()['remaining'])
        for i in range(2):
            self.assertEqual(self.client.post(url, {'body': '답변'}).status_code, 200)
        self.assertEqual(room.messages.count(), 4)

    def test_edit_direct_limit_keeps_previous_messages(self):
        self.setup_room()
        self.client.force_login(self.users[0])
        self.assertEqual(self.client.post(self.url, {'body': '질문'}).status_code, 200)
        save_chat(self.activity, self.limit_plan(1, 'direct'))
        self.assertEqual(self.client.post(self.url, {'body': '초과'}).status_code, 403)
        save_chat(self.activity, self.limit_plan(3, 'direct'))
        self.assertEqual(self.client.get(self.url).json()['remaining'], 2)
        save_chat(self.activity, self.limit_plan(None, 'direct'))
        self.assertIsNone(self.client.get(self.url).json()['remaining'])
        self.assertEqual(self.client.post(self.url, {'body': '다시 질문'}).status_code, 200)

    def test_preparation_chat_details_and_access(self):
        self.teacher.name = '김교사'
        self.teacher.save(update_fields=['name'])
        self.setup_room('group', False, (1, 1, 2))
        self.client.force_login(self.users[0])
        url = reverse('take_test', args=[self.activity.pk])
        page = self.client.get(url)
        html = page.content.decode()
        self.assertLess(html.index('시험 시작하기'), html.index('채팅참여'))
        self.assertLess(html.index('채팅참여'), html.index('대시보드로 돌아가기'))
        for text in ['채팅방 종류', '모둠별 채팅방 · 1모둠', '활동 기간', '채팅 상대',
                     '김교사 선생님', '2반 2번 학생2', '남은 채팅 횟수', '무제한']:
            self.assertContains(page, text)
        details = html.split('<dl class="chat-info">')[1].split('</dl>')[0]
        self.assertNotIn('학생1', details)
        self.assertNotIn('학생3', details)
        self.assertIn(timezone.localtime(self.activity.deadline).strftime('%Y. %m. %d. %H:%M'), details)
        save_chat(self.activity, self.limit_plan(3, 'direct'))
        page = self.client.get(url)
        self.assertContains(page, '교사학생 1:1 채팅방')
        self.assertContains(page, '확인 중…')
        self.assertNotIn('학생2', page.content.decode().split('<dl class="chat-info">')[1].split('</dl>')[0])

    def test_teacher_toggle_reopens_editable_chat_and_retains_limits(self):
        save_chat(self.activity, self.limit_plan(1))
        room = self.activity.chat_rooms.get()
        url = reverse('chat_messages', args=[room.pk])
        toggle = reverse('toggle_activity_status', args=[self.activity.pk])
        self.activity.deadline = timezone.now() - timedelta(minutes=5)
        self.activity.allow_edit_after_submission = True
        self.activity.save()
        self.client.force_login(self.users[0])
        self.assertEqual(self.client.post(url, {'body': '마감'}).status_code, 403)
        self.client.force_login(self.teacher)
        self.client.post(toggle)
        self.assertEqual(self.client.get(url).json()['closed'], '')
        self.assertEqual(self.client.post(url, {'body': '다시 시작'}).status_code, 200)
        self.client.force_login(self.users[0])
        self.assertEqual(self.client.get(url).json()['closed'], '')
        self.assertEqual(self.client.post(url, {'body': '질문'}).status_code, 200)
        self.assertEqual(self.client.post(url, {'body': '횟수 초과'}).status_code, 403)
        self.client.force_login(self.teacher)
        self.client.post(toggle)
        self.client.force_login(self.users[1])
        self.assertTrue(self.client.get(url).json()['closed'])
        self.assertEqual(self.client.post(url, {'body': '중지'}).status_code, 403)
        self.assertEqual(len(self.client.get(url).json()['messages']), 2)
