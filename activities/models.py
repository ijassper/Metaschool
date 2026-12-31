import os # 파일 경로 처리
from django.db import models
from django.db.models import Q
from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from accounts.models import Student
from django.utils import timezone


class Activity(models.Model):
    COPY_PROTECTED_EXAM_MODES = frozenset({'CLOSED_LOCK', 'OPEN_LOCK'})

    # --- [1. 분류 및 유형] ---
    CATEGORY_CHOICES = [
        ('ESSAY', '교과 논술형 평가'),
        ('SUBJECT_ACTIVITY', '교과 수업활동'),
        ('SCHOOL_EVENT', '교내 행사활동'),
        ('CREATIVE', '자율활동'),
        ('CLUB', '동아리활동'),
        ('CAREER', '진로활동'),
        ('SCHOOL_LIFE', '기타 학교생활'),
        ('WRITING', '기초 쓰기 활동'),
    ]
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default='ESSAY', verbose_name="활동 유형")
    sub_category = models.CharField(max_length=50, blank=True, null=True, verbose_name="소메뉴명")
    
    # --- [2. 소속 및 담당] ---
    teacher = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, verbose_name="담당 교사")
    subject_name = models.CharField(max_length=50, verbose_name="과목명/활동분류") 
    section = models.TextField(verbose_name="평가영역/활동명")
    title = models.TextField(verbose_name="주제")

    # --- [3. 활동 상세 내용] ---
    # 여러 textarea를 합쳐서 저장하거나 단일 문항을 저장하는 필드
    question = models.TextField(verbose_name="평가/활동 문항", blank=True)
    reference_material = models.TextField(null=True, blank=True, verbose_name="참고 자료")
    youtube_references = models.JSONField(default=list, blank=True, verbose_name="참고 YouTube")
    conditions = models.TextField(null=True, blank=True, verbose_name="작성 조건")
    attachment = models.FileField(upload_to='activity_files/%Y/%m/%d/', null=True, blank=True, verbose_name="첨부파일")
    
    # --- [4. 응시 및 제한 설정] ---
    EXAM_MODE_CHOICES = [
        ('CLOSED_LOCK', '폐쇄형 + 복사금지'),
        ('CLOSED_FREE', '폐쇄형 + 복사허용'),
        ('OPEN_LOCK', '개방형 + 복사금지'),
        ('OPEN_FREE', '개방형 + 복사허용'),
    ]
    exam_mode = models.CharField(max_length=11, choices=EXAM_MODE_CHOICES, default='CLOSED_LOCK', verbose_name="응시 환경")
    allow_edit_after_submission = models.BooleanField(default=True, verbose_name="제출 후 수정 허용")
    proctor_mode = models.BooleanField(default=False, verbose_name="감독 모드")
    proctor_capture_enabled = models.BooleanField(default=True, verbose_name="감독 화면 수신 허용")
    PROCTOR_CAPTURE_SCOPE_CHOICES = [
        ('FULL_DISPLAY', '전체 화면 감독'),
        ('APP_ONLY', '인그리드 앱만 감독'),
    ]
    proctor_capture_scope = models.CharField(
        max_length=20,
        choices=PROCTOR_CAPTURE_SCOPE_CHOICES,
        default='FULL_DISPLAY',
        verbose_name='감독 녹화 범위',
    )
    char_limit = models.IntegerField(default=0, verbose_name="분량 제한(자)") # 0은 무제한
    LIMIT_TYPE_CHOICES = [
        ('NONE', '제한 없음'),
        ('RANGE', '글자 수 범위 제한'),
        ('MAX', '글자 수 이내'),
        ('MIN', '글자 수 이상'),
    ]
    limit_type = models.CharField(
        max_length=5, choices=LIMIT_TYPE_CHOICES, default='NONE', verbose_name='글자 수 제한 유형'
    )
    limit_count = models.PositiveIntegerField(
        default=0,
        validators=[MinValueValidator(0), MaxValueValidator(10000)],
        verbose_name='글자 수 제한 기준',
    )
    min_length = models.PositiveIntegerField(
        default=0,
        validators=[MinValueValidator(0), MaxValueValidator(99999)],
        verbose_name='최소 글자 수',
    )
    max_length = models.PositiveIntegerField(
        default=99999,
        validators=[MinValueValidator(0), MaxValueValidator(99999)],
        verbose_name='최대 글자 수',
    )
    result = models.TextField(blank=True, verbose_name="평가 결과/피드백", help_text="학생에게 보여줄 피드백")

    # --- [4-1. 타자 연습 전용 설정] ---
    TYPING_TYPE_CHOICES = [
        ('SHORT_MISSION', '단시간 미션'),
        ('SHORT_TEAM', '단시간 팀플레이'),
        ('LONG_SELF', '장기간 자율 훈련'),
    ]
    TYPING_POSITION_CHOICES = [
        ('LEFT', '왼손 키보드 연습'),
        ('RIGHT', '오른손 키보드 연습'),
        ('BOTH', '양손 키보드 연습'),
        ('WORD', '단어 연습'),
        ('SENTENCE', '문장 연습'),
        ('PARAGRAPH', '문단 연습'),
    ]
    TYPING_LEVEL_CHOICES = [
        ('BEGINNER_0', '타자 처음 왕초보'),
        ('BEGINNER_1', '독수리 타자'),
        ('INTERMEDIATE', '키보드 더듬더듬'),
        ('ADVANCED', '약간 능숙'),
        ('FAST', '고속 타자'),
        ('MASTER', '초고수 타자'),
    ]
    typing_type = models.CharField(max_length=20, choices=TYPING_TYPE_CHOICES, blank=True, default='', verbose_name="타자 연습 유형")
    typing_position = models.CharField(max_length=20, choices=TYPING_POSITION_CHOICES, blank=True, default='', verbose_name="타자 연습 위치")
    typing_level = models.CharField(max_length=20, choices=TYPING_LEVEL_CHOICES, blank=True, default='', verbose_name="타자 연습 수준")
    duration = models.PositiveIntegerField(null=True, blank=True, verbose_name="활동 시간(분)")
    show_keyboard = models.BooleanField(default=True, verbose_name="화면 키보드 표시")
    target_data = models.TextField(blank=True, default='', verbose_name="타자 연습 지문 데이터")

    # --- [4-2. 수업 노트/연습장 전용 설정] ---
    NOTE_TEMPLATE_CHOICES = [
        ('BLANK', '무지'), ('LINED_LARGE', '줄노트(대)'),
        ('LINED_MEDIUM', '줄노트(중)'), ('LINED_SMALL', '줄노트(소)'),
        ('MANUSCRIPT', '원고지'),
    ]
    NOTE_PALETTE_CHOICES = [
        ('WHITE', '무지(흰 배경)'), ('CREAM', '크림'), ('PINK', '핑크'), ('LAVENDER', '라벤더'),
        ('BLUE', '블루'), ('MINT', '민트'),
    ]
    NOTE_PALETTE_HEX = {
        'WHITE': '#FFFFFF', 'CREAM': '#FFF9F0', 'PINK': '#FFF1F7', 'LAVENDER': '#F7F1FF',
        'BLUE': '#EFF7FF', 'MINT': '#EFFBF6',
    }
    note_template = models.CharField(max_length=20, choices=NOTE_TEMPLATE_CHOICES, blank=True, default='', verbose_name='노트 양식')
    note_background = models.CharField(max_length=20, choices=NOTE_PALETTE_CHOICES, blank=True, default='', verbose_name='노트 배경 색상')

    # --- [5. 시간 관리 (핵심)] ---
    # 평가 생성일: 교사가 저장 버튼을 누른 시점 (자동 저장)
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="평가 생성일")
    # 수업 일시: 실제 활동이 일어나는 시간 (직접 입력)
    activity_date = models.DateTimeField(null=True, blank=True, verbose_name="수업/활동 일시")
    # 제출 기한: 학생 응시 마감 시간 (직접 입력)
    deadline = models.DateTimeField(null=True, blank=True, verbose_name="제출 기한")
    # 응시 시작 시간: 비어 있으면 저장 시점으로 자동 지정
    start_time = models.DateTimeField(null=True, blank=True, verbose_name="응시 시작 시간")
    # AI 분석 완료 시간 (시스템 기록)
    ai_updated_at = models.DateTimeField(null=True, blank=True, verbose_name="AI 분석 일시")

    # [기타 중요 정보 (AI 분석용)]
    achievement_standard = models.TextField(blank=True, null=True, verbose_name="성취 기준")
    evaluation_elements = models.TextField(blank=True, null=True, verbose_name="평가 요소")

    # [학생 답안지 문항 제목 커스텀]
    # 교사가 "활동 내용", "성과" 등을 직접 입력하여 저장
    q1_title = models.TextField(default="항목 1", verbose_name="문항 1 제목")
    q2_title = models.TextField(default="항목 2", verbose_name="문항 2 제목")
    q3_title = models.TextField(default="항목 3", verbose_name="문항 3 제목")

    # --- [6. 대상 및 상태] ---
    target_students = models.ManyToManyField('accounts.Student', blank=True, related_name='activities', verbose_name="대상 학생")
    is_active = models.BooleanField(default=False, verbose_name="활성화 여부")
    is_paused = models.BooleanField(default=False, verbose_name="교사 일시중지 여부")
    is_force_open = models.BooleanField(default=False, verbose_name="교사 수동 개방 여부")

    # --- [기타 중요 정보 (AI 분석용)] ---
    achievement_standard = models.TextField(blank=True, null=True, verbose_name="성취 기준")
    evaluation_elements = models.TextField(blank=True, null=True, verbose_name="평가 요소")

    # 특정 학생이 답안 제출을 완료했는지 확인하는 함수
    def get_student_answer(self, student):
        """특정 학생이 이 활동에 대해 작성한 답안 객체를 반환 (없으면 None)"""
        # Answer 모델을 함수 내부에서 임포트하여 순환 참조 에러를 방지합니다.
        from .models import Answer
        return Answer.objects.filter(question__activity=self, student=student).first()

    @property
    def is_notebook(self):
        return self.sub_category in {'다목적 연습장', '수업 노트/연습장'}

    @property
    def note_background_hex(self):
        return self.NOTE_PALETTE_HEX.get(self.note_background, self.NOTE_PALETTE_HEX['CREAM'])

    @property
    def character_limit_label(self):
        if self.limit_type == 'RANGE':
            if self.min_length <= 0 and self.max_length >= 99999:
                return '제한 없음'
            if self.min_length <= 0:
                return f'{self.max_length}자 이내'
            if self.max_length >= 99999:
                return f'{self.min_length}자 이상'
            return f'{self.min_length}자 이상 ~ {self.max_length}자 이내'
        if self.limit_type == 'MAX' and self.limit_count:
            return f'{self.limit_count}자 이내'
        if self.limit_type == 'MIN' and self.limit_count:
            return f'{self.limit_count}자 이상'
        return '제한 없음'

    class Meta:
        verbose_name = "활동 및 평가"
        verbose_name_plural = "활동 및 평가 목록"
        ordering = ['-created_at']

    def __str__(self):
        return f"[{self.get_category_display()}] {self.title}"

    # 제출된 답안 수와 대상 학생 수 계산을 위한 프로퍼티
    @property
    def submit_count(self):
        """실제 제출을 완료한 학생 수 계산"""
        from .models import Answer
        return Answer.objects.filter(question__activity=self, submitted_at__isnull=False).count()

    # 제출률 계산 프로퍼티
    @property
    def target_count(self):
        """전체 응시 대상 학생 수"""
        return self.target_students.count()
    
    # 상태를 실시간으로 판단하는 프로퍼티
    @property
    def is_effectively_active(self):
        return self.is_attainable

    def get_current_status(self, now=None):
        """현재 시각과 응시 기간을 기준으로 예약/진행/마감 상태를 반환합니다."""
        now = now or timezone.now()
        if self.is_paused:
            return 'PAUSED'
        if self.is_force_open:
            return 'FORCE_OPEN'
        if self.start_time and now < self.start_time:
            return 'SCHEDULED'
        if self.deadline and now > self.deadline:
            return 'CLOSED'
        return 'ONGOING' if self.is_active else 'INACTIVE'

    @property
    def is_schedule_controlled(self):
        return bool(self.start_time or self.deadline)

    def sync_schedule_state(self, now=None, *, save=False):
        """응시 기간에 맞춰 수동 상태 필드를 보정하고 변경 여부를 반환합니다."""
        now = now or timezone.now()
        should_be_active = (
            (not self.start_time or self.start_time <= now)
            and (not self.deadline or now <= self.deadline)
        )
        changed = self.is_active != should_be_active
        self.is_active = should_be_active
        if changed and save and self.pk:
            self.save(update_fields=['is_active'])
        return changed

    @classmethod
    def sync_scheduled_states(cls, queryset=None, now=None):
        """목록에 포함될 활동들의 상태를 두 번의 UPDATE로 일괄 보정합니다."""
        now = now or timezone.now()
        queryset = queryset if queryset is not None else cls.objects.all()
        in_period = (
            (Q(start_time__isnull=True) | Q(start_time__lte=now))
            & (Q(deadline__isnull=True) | Q(deadline__gte=now))
        )
        queryset.filter(in_period).exclude(is_active=True).update(is_active=True)
        queryset.exclude(in_period).exclude(is_active=False).update(is_active=False)

    @property
    def is_attainable(self):
        if self.is_paused:
            return False
        if self.is_force_open:
            return True
        if not self.is_active:
            return False
        if self.start_time and timezone.now() < self.start_time:
            return False
        if self.deadline and timezone.now() > self.deadline:
            return False
        return True

    @property
    def is_viewable(self):
        return True

    def get_student_exam_state(self, answer=None):
        if answer and answer.submitted_at:
            if (
                self.allow_edit_after_submission
                and self.is_attainable
                and not answer.has_followup_on_latest_submission()
            ):
                return "submitted_editable"
            return "submitted_locked"
        if not self.is_attainable:
            return "unavailable"
        return "available"

    def can_student_enter(self, answer=None):
        if not self.is_attainable:
            return False
        if answer and answer.submitted_at:
            if not self.allow_edit_after_submission:
                return False
            if answer.has_followup_on_latest_submission():
                return False
        return True

    @property
    def is_copy_protected(self):
        """복사 제한이 적용되는 응시 환경인지 반환합니다."""
        return self.exam_mode in self.COPY_PROTECTED_EXAM_MODES or self.exam_mode == 'CLOSED'

    @property
    def status_text(self):
        if self.is_paused:
            return "수동 마감"
        if self.is_force_open:
            return "수동 개방 중"
        if self.start_time and timezone.now() < self.start_time:
            return "예약됨"
        if self.deadline and timezone.now() > self.deadline:
            return "마감됨"
        if self.is_attainable:
            return "진행중"
        return "대기중"

    @property
    def status_code(self):
        if self.is_paused:
            return "PAUSED"
        if self.is_force_open:
            return "FORCE_OPEN"
        if self.start_time and timezone.now() < self.start_time:
            return "SCHEDULED"
        if self.deadline and timezone.now() > self.deadline:
            return "CLOSED"
        if self.is_attainable:
            return "ONGOING"
        return "READY"

    def get_status_display(self):
        return self.status_text

    # 파일명만 추출하는 프로퍼티
    @property
    def filename(self):
        if self.attachment:
            # 파일 경로에서 마지막 이름만 추출 (예: 'abc.pdf')
            return os.path.basename(self.attachment.name)
        return ""

class Question(models.Model):
    activity = models.ForeignKey(Activity, on_delete=models.CASCADE, related_name='questions')
    
    # 스케치의 상세 항목들
    content = models.TextField(verbose_name="평가 문항")
    reference = models.TextField(blank=True, verbose_name="참고 자료")
    conditions = models.TextField(blank=True, verbose_name="작성 조건")
    max_length = models.IntegerField(null=True, blank=True, verbose_name="분량 제한(자)")

    def __str__(self):
        return f"문항: {self.activity.title}"

# 학생 답안
def submission_snapshot_content(snapshot, activity):
    """Render the answer captured at submission, independently of later drafts."""
    snapshot = snapshot or {}
    pages = snapshot.get('notebook_pages') or []
    written_pages = [str(page).strip() for page in pages if str(page or '').strip()]
    if written_pages:
        return '\n\n'.join(written_pages)

    answer_items = [
        (activity.q1_title, snapshot.get('ans_q1')),
        (activity.q2_title, snapshot.get('ans_q2')),
        (activity.q3_title, snapshot.get('ans_q3')),
    ]
    written_items = [
        ((title or '').strip(), (value or '').strip())
        for title, value in answer_items if (value or '').strip()
    ]
    if len(written_items) == 1:
        return written_items[0][1]
    return '\n\n'.join(
        f'[{title}]\n{value}' if title else value
        for title, value in written_items
    )


class Answer(models.Model):
    class Score(models.IntegerChoices):
        ZERO = 0, "0점"
        ONE = 1, "1점"
        TWO = 2, "2점"
        THREE = 3, "3점"
        FOUR = 4, "4점"
        FIVE = 5, "5점"

    student = models.ForeignKey(Student, on_delete=models.CASCADE)
    question = models.ForeignKey(Question, on_delete=models.CASCADE)
    # 기존 content는 유지(호환성)하되, 항목별 답변 필드 추가
    ans_q1 = models.TextField(blank=True, null=True, verbose_name="항목 1 답변")
    ans_q2 = models.TextField(blank=True, null=True, verbose_name="항목 2 답변")
    ans_q3 = models.TextField(blank=True, null=True, verbose_name="항목 3 답변")
    notebook_pages = models.JSONField(default=list, blank=True, verbose_name="노트 페이지")
    score = models.PositiveSmallIntegerField(
        choices=Score.choices,
        null=True,
        blank=True,
        verbose_name="퀵 점수",
    )
    content = models.TextField(verbose_name="통합 답안", blank=True) # 전체 합본용
    submitted_at = models.DateTimeField(null=True, blank=True, verbose_name="제출/수정 시간")
    activity_log = models.TextField(blank=True, default="", verbose_name="활동 로그")
    ai_result = models.TextField(blank=True, null=True, verbose_name="AI 분석 결과")
    ai_updated_at = models.DateTimeField(null=True, blank=True, verbose_name="AI 분석 일시")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="마지막 수정 시간")

    @property
    def display_content(self):
        """실제로 작성된 답안만 조합하여 비활성 문항의 빈 [] 표기를 제거합니다."""
        activity = self.question.activity
        answer_items = [
            (activity.q1_title, self.ans_q1),
            (activity.q2_title, self.ans_q2),
            (activity.q3_title, self.ans_q3),
        ]
        written_items = [
            ((title or '').strip(), (answer or '').strip())
            for title, answer in answer_items
            if (answer or '').strip()
        ]

        if len(written_items) == 1:
            return written_items[0][1]
        if written_items:
            return '\n\n'.join(
                f'[{title}]\n{answer}' if title else answer
                for title, answer in written_items
            )

        # 레거시 통합 답안은 독립된 빈 대괄호 행만 제거합니다.
        return '\n'.join(
            line for line in (self.content or '').splitlines()
            if line.strip() != '[]'
        ).strip()

    @property
    def has_started(self):
        """점수 레코드 존재와 무관한 실제 응시 시작 여부입니다."""
        return bool(
            self.submitted_at
            or (self.activity_log or '').strip()
            or self.display_content.strip()
        )

    def latest_submission_revision(self):
        """현재 학생 답안을 대표하는 가장 최신 최종 제출 버전을 반환합니다."""
        prefetched = getattr(self, '_prefetched_objects_cache', {}).get('submission_revisions')
        if prefetched is not None:
            return max(prefetched, key=lambda item: (item.version, item.id), default=None)
        return self.submission_revisions.order_by('-version', '-id').first()

    def has_followup_on_latest_submission(self):
        """최신 답안 버전에 AI 작업이나 확정 피드백이 연결되었는지 확인합니다."""
        revision = self.latest_submission_revision()
        if not revision:
            # 버전 도입 전 생성된 레거시 피드백도 수정 잠금 대상으로 유지합니다.
            return self.feedback_sessions.exists() or self.feedback_results.exists()
        prefetched = getattr(revision, '_prefetched_objects_cache', {})
        sessions = prefetched.get('feedback_sessions')
        results = prefetched.get('feedback_results')
        if sessions is not None and results is not None:
            return bool(sessions or results)
        return revision.feedback_sessions.exists() or revision.feedback_results.exists()

    def participation_status(self, *, deadline_passed=False):
        """응시 이력을 기준으로 미응시·미제출·제출 상태를 구분합니다."""
        if self.absence_type:
            return '결시'
        has_content = bool(self.display_content.strip())
        if self.submitted_at:
            return '제출 완료' if has_content else '백지 제출'
        if not self.has_started:
            return '미응시'
        return '미제출' if deadline_passed else '응시 중'
    
     # 결시 사유 선택지
    class Absence(models.TextChoices):
        NONE = '', '-'
        SICK = '병결', '병결'
        PUBLIC = '공결', '공결'
        ACK = '인정결', '인정결'
        NACK = '미인정결', '미인정결'

    # 결시 사유 필드
    absence_type = models.CharField(
        max_length=10, 
        choices=Absence.choices, 
        default=Absence.NONE, 
        verbose_name="결시 사유"
    )
    # 선생님 특이사항 메모 (비공개)
    note = models.TextField(blank=True, verbose_name="특이사항(교사 메모)")


class AnswerDraftRevision(models.Model):
    """학생이 복구할 수 있도록 제한적으로 보관하는 자동저장 답안 이력입니다."""

    class SaveReason(models.TextChoices):
        PERIODIC = 'PERIODIC', '정기 자동저장'
        DESTRUCTIVE_EDIT = 'DESTRUCTIVE_EDIT', '대량 삭제 직전'
        MANUAL = 'MANUAL', '수동 임시저장'
        PAGE_EXIT = 'PAGE_EXIT', '페이지 이동 전'
        AUTO_RECOVERY = 'AUTO_RECOVERY', '비정상 종료 자동복구'
        CONFLICT_BACKUP = 'CONFLICT_BACKUP', '저장 충돌 후보 보관'

    answer = models.ForeignKey(
        Answer,
        on_delete=models.CASCADE,
        related_name='draft_revisions',
        verbose_name='답안',
    )
    content_snapshot = models.JSONField(default=dict, verbose_name='답안 스냅샷')
    char_count = models.PositiveIntegerField(default=0, verbose_name='공백 포함 글자 수')
    fingerprint = models.CharField(max_length=64, verbose_name='내용 지문')
    save_reason = models.CharField(
        max_length=20,
        choices=SaveReason.choices,
        default=SaveReason.PERIODIC,
        verbose_name='저장 사유',
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='저장 일시')

    class Meta:
        verbose_name = '자동저장 답안 이력'
        verbose_name_plural = '자동저장 답안 이력 목록'
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(fields=['answer', '-created_at'], name='draft_revision_answer_idx'),
        ]

    def __str__(self):
        return f'{self.answer} · {self.created_at:%Y-%m-%d %H:%M:%S}'


class AnswerSubmissionReceipt(models.Model):
    answer = models.ForeignKey(Answer, on_delete=models.CASCADE, related_name='submission_receipts')
    token = models.UUIDField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['answer', 'token'], name='unique_answer_submission_receipt'),
        ]


class AnswerSubmissionRevision(models.Model):
    """학생이 최종 제출할 때마다 보존하는 답안 버전입니다."""

    answer = models.ForeignKey(
        Answer,
        on_delete=models.CASCADE,
        related_name='submission_revisions',
        verbose_name='답안',
    )
    version = models.PositiveIntegerField(verbose_name='답안 버전')
    content_snapshot = models.JSONField(default=dict, verbose_name='제출 답안 스냅샷')
    submitted_at = models.DateTimeField(verbose_name='제출 일시')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='기록 일시')

    class Meta:
        verbose_name = '제출 답안 버전'
        verbose_name_plural = '제출 답안 버전 목록'
        ordering = ['version', 'id']
        constraints = [
            models.UniqueConstraint(fields=['answer', 'version'], name='unique_answer_submission_version'),
        ]
        indexes = [
            models.Index(fields=['answer', 'version'], name='answer_submission_ver_idx'),
        ]

    @property
    def display_title(self):
        return '답안' if self.version == 1 else f'답안{self.version}'

    def __str__(self):
        return f'{self.answer} · {self.display_title}'


class AnswerRewriteDraft(models.Model):
    """고쳐쓰기 제출 전 내용은 원본 답안과 분리해 보관합니다."""

    answer = models.OneToOneField(
        Answer, on_delete=models.CASCADE, related_name='rewrite_draft', verbose_name='원본 답안'
    )
    base_revision = models.ForeignKey(
        AnswerSubmissionRevision, on_delete=models.CASCADE, null=True, blank=True,
        related_name='rewrite_drafts', verbose_name='고쳐쓰기 기준 제출본'
    )
    content_snapshot = models.JSONField(default=dict, verbose_name='고쳐쓰기 임시 내용')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='마지막 임시저장 시간')

    class Meta:
        verbose_name = '고쳐쓰기 임시저장'
        verbose_name_plural = '고쳐쓰기 임시저장 목록'


class ActivityStudentScore(models.Model):
    """제출 답안 버전에 연결해 보관하는 퀵 점수입니다."""

    activity = models.ForeignKey(
        Activity,
        on_delete=models.CASCADE,
        related_name='student_scores',
        verbose_name='활동',
    )
    student = models.ForeignKey(
        Student,
        on_delete=models.CASCADE,
        related_name='activity_scores',
        verbose_name='학생',
    )
    answer_revision = models.ForeignKey(
        AnswerSubmissionRevision,
        on_delete=models.CASCADE,
        related_name='quick_scores',
        null=True,
        blank=True,
        verbose_name='제출 답안 버전',
    )
    score = models.PositiveSmallIntegerField(choices=Answer.Score.choices, verbose_name='점수')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='생성 일시')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='수정 일시')

    class Meta:
        verbose_name = '활동별 학생 점수'
        verbose_name_plural = '활동별 학생 점수 목록'
        constraints = [
            models.UniqueConstraint(
                fields=['answer_revision'],
                name='unique_answer_revision_quick_score',
            )
        ]
        indexes = [
            models.Index(fields=['activity', 'student'], name='activity_student_score_idx')
        ]

    def __str__(self):
        return f'{self.activity} · {self.student} · {self.score}점'


class ProctorSnapshot(models.Model):
    """감독 모드에서 학생이 공유한 화면의 저해상도 주기 스냅숏."""

    activity = models.ForeignKey(
        Activity, on_delete=models.CASCADE, related_name='proctor_snapshots', verbose_name='활동'
    )
    student = models.ForeignKey(
        Student, on_delete=models.CASCADE, related_name='proctor_snapshots', verbose_name='학생'
    )
    image = models.FileField(upload_to='proctor_snapshots/%Y/%m/%d/', verbose_name='화면 이미지')
    client_captured_at = models.DateTimeField(null=True, blank=True, verbose_name='학생 기기 촬영 시각')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='서버 수신 시각')

    class Meta:
        verbose_name = '감독 화면 스냅숏'
        verbose_name_plural = '감독 화면 스냅숏 목록'
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(fields=['activity', 'student', '-created_at'], name='proctor_activity_student_idx'),
            models.Index(fields=['activity', '-created_at'], name='proctor_activity_time_idx'),
        ]

    def __str__(self):
        return f'{self.activity} · {self.student} · {self.created_at:%Y-%m-%d %H:%M:%S}'


class ProctorSession(models.Model):
    """활동별 학생 감독 연결의 현재 상태."""

    class Status(models.TextChoices):
        WAITING = 'WAITING', '대기'
        RECORDING = 'RECORDING', '녹화 중'
        AWAY = 'AWAY', '앱 이탈'
        DISCONNECTED = 'DISCONNECTED', '연결 끊김'
        ENDED = 'ENDED', '종료'
        ERROR = 'ERROR', '오류'

    class SecurityStatus(models.TextChoices):
        UNKNOWN = 'UNKNOWN', '확인 중'
        SECURE = 'SECURE', '보안 정상'
        PINNING_RELEASED = 'PINNING_RELEASED', '화면 고정 해제'
        NOT_REQUIRED = 'NOT_REQUIRED', '화면 고정 미적용'

    activity = models.ForeignKey(
        Activity, on_delete=models.CASCADE, related_name='proctor_sessions', verbose_name='활동'
    )
    student = models.ForeignKey(
        Student, on_delete=models.CASCADE, related_name='proctor_sessions', verbose_name='학생'
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.WAITING)
    started_at = models.DateTimeField(null=True, blank=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    left_at = models.DateTimeField(null=True, blank=True)
    returned_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    capture_token = models.CharField(max_length=32, blank=True)
    last_message = models.CharField(max_length=255, blank=True)
    app_version = models.CharField(max_length=32, blank=True, verbose_name='학생 앱 버전')
    android_version = models.CharField(max_length=32, blank=True, verbose_name='Android 버전')
    device_model = models.CharField(max_length=100, blank=True, verbose_name='기기 모델')
    capture_scope = models.CharField(max_length=20, blank=True, verbose_name='감독 범위')
    security_status = models.CharField(
        max_length=24,
        choices=SecurityStatus.choices,
        default=SecurityStatus.UNKNOWN,
        verbose_name='보안 상태',
    )
    security_updated_at = models.DateTimeField(null=True, blank=True, verbose_name='보안 상태 확인 시각')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['activity', 'student'], name='unique_proctor_session')
        ]
        indexes = [models.Index(fields=['activity', 'status'], name='proctor_session_status_idx')]

    def __str__(self):
        return f'{self.activity} · {self.student} · {self.get_status_display()}'


class ProctorEvent(models.Model):
    """감독 앱에서 발생한 상태 변경의 감사 이력."""

    class EventType(models.TextChoices):
        CAPTURE_STARTED = 'CAPTURE_STARTED', '녹화 시작'
        APP_BACKGROUND = 'APP_BACKGROUND', '앱 이탈'
        APP_FOREGROUND = 'APP_FOREGROUND', '앱 복귀'
        CAPTURE_STOPPED = 'CAPTURE_STOPPED', '녹화 중단'
        EXAM_ENDED = 'EXAM_ENDED', '시험 종료'
        ERROR = 'ERROR', '오류'
        SECURITY_ACTIVE = 'SECURITY_ACTIVE', '보안 정상'
        PINNING_RELEASED = 'PINNING_RELEASED', '화면 고정 해제'
        SECURITY_NOT_REQUIRED = 'SECURITY_NOT_REQUIRED', '화면 고정 미적용'

    session = models.ForeignKey(
        ProctorSession, on_delete=models.CASCADE, related_name='events', verbose_name='감독 세션'
    )
    event_type = models.CharField(max_length=30, choices=EventType.choices)
    client_occurred_at = models.DateTimeField(null=True, blank=True)
    message = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [models.Index(fields=['session', '-created_at'], name='proctor_event_time_idx')]

    def __str__(self):
        return f'{self.session} · {self.get_event_type_display()}'


class ProctorReview(models.Model):
    """교사가 날짜별 학생 감독 기록을 검토한 결과."""

    class Status(models.TextChoices):
        UNREVIEWED = 'UNREVIEWED', '미검토'
        CLEARED = 'CLEARED', '이상 없음'
        ATTENTION = 'ATTENTION', '확인 필요'

    activity = models.ForeignKey(
        Activity, on_delete=models.CASCADE, related_name='proctor_reviews', verbose_name='활동'
    )
    student = models.ForeignKey(
        Student, on_delete=models.CASCADE, related_name='proctor_reviews', verbose_name='학생'
    )
    review_date = models.DateField(verbose_name='기록 날짜')
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.UNREVIEWED)
    note = models.CharField(max_length=500, blank=True, verbose_name='검토 메모')
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='proctor_reviews',
        verbose_name='검토자',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True, verbose_name='검토 시각')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['activity', 'student', 'review_date'],
                name='unique_proctor_review_day',
            )
        ]
        indexes = [
            models.Index(fields=['activity', 'review_date', 'status'], name='proctor_review_day_idx')
        ]

    def __str__(self):
        return f'{self.activity} · {self.student} · {self.review_date} · {self.get_status_display()}'


class CourseNotebook(models.Model):
    """과목·단원·촬영 페이지를 담는 교과 수업 노트 보관함."""

    class Semester(models.TextChoices):
        FIRST = '1', '1학기'
        SECOND = '2', '2학기'
        YEAR = 'YEAR', '전학기'

    COVER_COLOR_CHOICES = [
        ('PURPLE', '보라'), ('BLUE', '파랑'), ('GREEN', '초록'), ('YELLOW', '노랑'),
        ('ORANGE', '주황'), ('RED', '빨강'), ('PINK', '분홍'), ('LIME', '라임'),
    ]

    teacher = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name='course_notebooks', verbose_name='교사',
    )
    title = models.CharField(max_length=120, verbose_name='노트 이름')
    subject = models.CharField(max_length=60, verbose_name='과목명')
    academic_year = models.PositiveSmallIntegerField(verbose_name='학년도')
    semester = models.CharField(max_length=8, choices=Semester.choices, default=Semester.YEAR)
    description = models.TextField(blank=True, max_length=1000, verbose_name='사용 안내')
    cover_color = models.CharField(
        max_length=12, choices=COVER_COLOR_CHOICES, default='PURPLE', verbose_name='표지 색상'
    )
    target_students = models.ManyToManyField(
        Student, blank=True, related_name='course_notebooks', verbose_name='대상 학생'
    )
    is_archived = models.BooleanField(default=False, verbose_name='보관 처리')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-academic_year', 'semester', 'subject', 'title']
        indexes = [models.Index(fields=['teacher', 'is_archived'], name='course_note_teacher_idx')]
        verbose_name = '교과 수업 노트'
        verbose_name_plural = '교과 수업 노트 목록'

    def __str__(self):
        return f'{self.academic_year} {self.get_semester_display()} · {self.subject} · {self.title}'


class AttendanceReportFolder(models.Model):
    """교사가 대상 학생에게 배정하는 출결 신고서 보관함."""

    academic_year = models.PositiveSmallIntegerField(
        null=True, blank=True, verbose_name='학년도',
    )
    name = models.CharField(
        max_length=100,
        blank=True,
        default='',
        verbose_name='폴더명',
    )
    teacher = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='attendance_report_folders',
        verbose_name='담당 교사',
    )
    target_students = models.ManyToManyField(
        Student,
        blank=True,
        related_name='attendance_report_folders',
        verbose_name='대상 학생',
    )
    operation_start_date = models.DateField(
        null=True,
        blank=True,
        verbose_name='운영 시작일',
    )
    operation_end_date = models.DateField(
        null=True,
        blank=True,
        verbose_name='운영 종료일',
    )
    is_active = models.BooleanField(default=True, verbose_name='사용 여부')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-id']
        constraints = [
            models.UniqueConstraint(
                fields=['teacher', 'academic_year'],
                name='unique_attendance_folder_teacher_year',
            ),
        ]
        indexes = [
            models.Index(fields=['teacher', 'is_active'], name='attendance_folder_teacher_idx'),
        ]
        verbose_name = '출결 신고서 폴더'
        verbose_name_plural = '출결 신고서 폴더 목록'

    def __str__(self):
        if self.name:
            return self.name
        created = timezone.localtime(self.created_at).strftime('%Y.%m.%d') if self.created_at else ''
        return f'{created} 출결 신고서 폴더'.strip()

    @property
    def display_name(self):
        return str(self)

    @property
    def is_within_operation_period(self):
        today = timezone.localdate()
        if self.operation_start_date and today < self.operation_start_date:
            return False
        if self.operation_end_date and today > self.operation_end_date:
            return False
        return self.is_active

    @property
    def operation_status(self):
        today = timezone.localdate()
        if not self.is_active:
            return '운영 중지'
        if self.operation_start_date and today < self.operation_start_date:
            return '예정'
        if self.operation_end_date and today > self.operation_end_date:
            return '만료'
        if not self.operation_start_date or not self.operation_end_date:
            return '기간 미지정'
        return '운영 중'

    @property
    def submitted_count(self):
        return self.reports.filter(submitted_at__isnull=False).values('student_id').distinct().count()


class AttendanceReport(models.Model):
    """학생이 작성하고 출력하는 질병·출석인정 출결 확인 신고서."""

    class AttendanceType(models.TextChoices):
        SICK_TARDY = 'SICK_TARDY', '질병지각'
        SICK_RESULT = 'SICK_RESULT', '질병결과'
        SICK_LEAVE = 'SICK_LEAVE', '질병조퇴'
        SICK_ABSENCE = 'SICK_ABSENCE', '질병결석'
        RECOGNIZED_TARDY = 'RECOGNIZED_TARDY', '인정지각'
        RECOGNIZED_RESULT = 'RECOGNIZED_RESULT', '인정결과'
        RECOGNIZED_LEAVE = 'RECOGNIZED_LEAVE', '인정조퇴'
        RECOGNIZED_ABSENCE = 'RECOGNIZED_ABSENCE', '인정결석'
        UNEXCUSED_TARDY = 'UNEXCUSED_TARDY', '미인정지각'
        UNEXCUSED_RESULT = 'UNEXCUSED_RESULT', '미인정결과'
        UNEXCUSED_LEAVE = 'UNEXCUSED_LEAVE', '미인정조퇴'
        UNEXCUSED_ABSENCE = 'UNEXCUSED_ABSENCE', '미인정결석'

    class Period(models.TextChoices):
        HOMEROOM = 'HOMEROOM', '조회'
        PERIOD_1 = '1', '1교시'
        PERIOD_2 = '2', '2교시'
        PERIOD_3 = '3', '3교시'
        PERIOD_4 = '4', '4교시'
        PERIOD_5 = '5', '5교시'
        PERIOD_6 = '6', '6교시'
        PERIOD_7 = '7', '7교시'
        PERIOD_8 = '8', '8교시'
        PERIOD_9 = '9', '9교시'
        PERIOD_10 = '10', '10교시'
        CLOSING = 'CLOSING', '종례'

    folder = models.ForeignKey(
        AttendanceReportFolder,
        on_delete=models.CASCADE,
        related_name='reports',
        verbose_name='출결 신고서 폴더',
    )
    student = models.ForeignKey(
        Student,
        on_delete=models.CASCADE,
        related_name='attendance_reports',
        verbose_name='학생',
    )
    report_number = models.CharField(
        max_length=40, blank=True, default='', verbose_name='신고서 고유번호',
    )
    attendance_type = models.CharField(
        max_length=20,
        choices=AttendanceType.choices,
        verbose_name='출결명',
    )
    start_date = models.DateField(verbose_name='출결 시작일')
    end_date = models.DateField(null=True, blank=True, verbose_name='출결 종료일')
    start_period = models.CharField(
        max_length=12,
        choices=Period.choices,
        blank=True,
        verbose_name='시작 교시',
    )
    end_period = models.CharField(
        max_length=12,
        choices=Period.choices,
        blank=True,
        verbose_name='종료 교시',
    )
    reason = models.TextField(max_length=1000, verbose_name='출결 사유')
    written_date = models.DateField(verbose_name='작성 날짜')
    student_signature = models.CharField(max_length=100, verbose_name='학생 성명')
    student_signature_data = models.TextField(blank=True, default='', verbose_name='학생 필기 서명')
    guardian_signature = models.CharField(max_length=100, blank=True, default='', verbose_name='보호자 성명')
    guardian_signature_data = models.TextField(blank=True, default='', verbose_name='보호자 필기 서명')
    guardian_token = models.CharField(max_length=64, null=True, blank=True, unique=True, verbose_name='보호자 서명 링크 토큰')
    guardian_token_created_at = models.DateTimeField(null=True, blank=True, verbose_name='보호자 서명 링크 발급 시각')
    guardian_signed_at = models.DateTimeField(null=True, blank=True, verbose_name='보호자 서명 시각')
    confirmed_at = models.DateTimeField(null=True, blank=True, verbose_name='교사 확정 시각')
    reopened_at = models.DateTimeField(null=True, blank=True, verbose_name='교사 확정 취소 시각')
    submitted_at = models.DateTimeField(null=True, blank=True, verbose_name='제출 시각')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-submitted_at', '-updated_at']
        indexes = [
            models.Index(fields=['folder', 'submitted_at'], name='attendance_report_folder_idx'),
        ]
        verbose_name = '출결 확인 신고서'
        verbose_name_plural = '출결 확인 신고서 목록'

    def __str__(self):
        return f'{self.student.name} · {self.get_attendance_type_display()}'

    @property
    def absence_days(self):
        if not self.end_date:
            return 1
        return max((self.end_date - self.start_date).days + 1, 1)

    @property
    def is_absence(self):
        return self.attendance_type.endswith('_ABSENCE')

    @property
    def attendance_category(self):
        return self.attendance_type.rsplit('_', 1)[0]

    @property
    def attendance_kind(self):
        return self.attendance_type.rsplit('_', 1)[-1]

    @property
    def can_edit(self):
        return self.confirmed_at is None


class AttendanceReportSequence(models.Model):
    """삭제된 신고서의 번호를 다시 발급하지 않기 위한 학생별 학년도 순번."""

    student = models.ForeignKey(Student, on_delete=models.CASCADE)
    academic_year = models.PositiveSmallIntegerField()
    last_number = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['student', 'academic_year'],
                name='unique_attendance_report_sequence',
            ),
        ]


class CourseNotebookSection(models.Model):
    """교사가 미리 구성한 단원 트리의 한 항목."""

    notebook = models.ForeignKey(
        CourseNotebook, on_delete=models.CASCADE,
        related_name='sections', verbose_name='교과 수업 노트',
    )
    parent = models.ForeignKey(
        'self', on_delete=models.CASCADE, null=True, blank=True,
        related_name='children', verbose_name='상위 단원',
    )
    title = models.CharField(max_length=100, verbose_name='단원명')
    depth = models.PositiveSmallIntegerField(default=0, verbose_name='깊이')
    position = models.PositiveIntegerField(default=0, verbose_name='표시 순서')

    class Meta:
        ordering = ['position', 'id']
        indexes = [models.Index(fields=['notebook', 'position'], name='course_section_order_idx')]
        verbose_name = '수업 노트 단원'
        verbose_name_plural = '수업 노트 단원 목록'

    def __str__(self):
        return f'{self.notebook.title} · {self.title}'


class CourseNotebookMaterial(models.Model):
    """교사가 노트에 공유하는 교재 파일."""

    notebook = models.ForeignKey(
        CourseNotebook, on_delete=models.CASCADE,
        related_name='materials', verbose_name='교과 수업 노트',
    )
    file = models.FileField(
        upload_to='course_notebook_materials/%Y/%m/%d/', verbose_name='교재 파일'
    )
    original_name = models.CharField(max_length=255, verbose_name='원본 파일명')
    content_type = models.CharField(max_length=120, blank=True, verbose_name='MIME 유형')
    size = models.PositiveBigIntegerField(default=0, verbose_name='파일 크기')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'id']
        verbose_name = '수업 노트 교재'
        verbose_name_plural = '수업 노트 교재 목록'

    def __str__(self):
        return f'{self.notebook.title} · {self.original_name}'


class CourseNotebookExemplar(models.Model):
    """A teacher's model lesson note for one date, subject and audience filter."""

    teacher = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    source_pages = models.ManyToManyField('CourseNotebookPage', related_name='model_notes', blank=True)
    note_date = models.DateField()
    subject = models.CharField(max_length=100)
    audience_key = models.CharField(max_length=64)
    text = models.TextField(blank=True)
    revision = models.PositiveIntegerField(default=0)
    generation_started_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['teacher', 'note_date', 'subject', 'audience_key'],
                name='unique_course_notebook_exemplar_scope',
            ),
        ]


class CourseNotebookAssessment(models.Model):
    """The latest generated or teacher-reviewed result for a scoped model note."""

    exemplar = models.ForeignKey(CourseNotebookExemplar, on_delete=models.CASCADE, related_name='assessments')
    student = models.ForeignKey(Student, on_delete=models.CASCADE)
    score_half_points = models.PositiveSmallIntegerField()
    feedback = models.TextField()
    distributed_result = models.JSONField(default=dict, blank=True)
    exemplar_revision = models.PositiveIntegerField()
    revision = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['exemplar', 'student'], name='unique_notebook_assessment_student'),
            models.CheckConstraint(check=models.Q(score_half_points__lte=20), name='notebook_assessment_score_max'),
        ]


class CourseNotebookPage(models.Model):
    """학생이 촬영해 올린 교과 수업 노트 한 페이지."""

    class OcrStatus(models.TextChoices):
        UPLOADED = 'UPLOADED', '변환 대기'
        PROCESSING = 'PROCESSING', '텍스트 변환 중'
        COMPLETED = 'COMPLETED', '변환 완료'
        NEEDS_REVIEW = 'NEEDS_REVIEW', '확인 필요'
        REVIEWED = 'REVIEWED', '학생 확인 완료'
        FAILED = 'FAILED', '변환 실패'

    notebook = models.ForeignKey(
        CourseNotebook, on_delete=models.CASCADE,
        related_name='pages', verbose_name='교과 수업 노트',
    )
    student = models.ForeignKey(
        Student, on_delete=models.CASCADE,
        related_name='course_notebook_pages', verbose_name='학생',
    )
    section = models.ForeignKey(
        CourseNotebookSection, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='pages', verbose_name='단원',
    )
    image = models.FileField(
        upload_to='course_notebooks/%Y/%m/%d/', verbose_name='노트 이미지'
    )
    processed_image = models.FileField(
        upload_to='course_notebooks/processed/%Y/%m/%d/', blank=True,
        verbose_name='보정된 노트 이미지',
    )
    memo = models.CharField(max_length=200, blank=True, verbose_name='한 줄 메모')
    ocr_status = models.CharField(
        max_length=20, choices=OcrStatus.choices, default=OcrStatus.UPLOADED,
        verbose_name='텍스트 변환 상태',
    )
    ocr_raw_text = models.TextField(blank=True, verbose_name='OCR 원문')
    ocr_corrected_text = models.TextField(blank=True, verbose_name='확인된 텍스트')
    ocr_layout = models.JSONField(default=dict, blank=True, verbose_name='문서 구조와 좌표')
    ocr_provider = models.CharField(max_length=40, blank=True, verbose_name='OCR 제공자')
    ocr_model_version = models.CharField(max_length=80, blank=True, verbose_name='OCR 모델 버전')
    ocr_confidence = models.FloatField(null=True, blank=True, verbose_name='OCR 신뢰도')
    ocr_error = models.CharField(max_length=500, blank=True, verbose_name='OCR 오류')
    ocr_usage = models.JSONField(default=dict, blank=True, verbose_name='OCR 사용량과 비용')
    ocr_processed_at = models.DateTimeField(null=True, blank=True, verbose_name='OCR 처리 시각')
    source_hash = models.CharField(max_length=64, blank=True, db_index=True, verbose_name='원본 이미지 해시')
    processing_version = models.PositiveSmallIntegerField(default=1, verbose_name='처리 버전')
    note_date = models.DateField(null=True, blank=True, db_index=True, verbose_name='노트 날짜')
    sort_order = models.PositiveIntegerField(null=True, blank=True, verbose_name='단원 내 순서')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['notebook', 'student', '-created_at'], name='course_page_lookup_idx'),
        ]
        verbose_name = '교과 수업 노트 페이지'
        verbose_name_plural = '교과 수업 노트 페이지 목록'

    def __str__(self):
        return f'{self.notebook.title} · {self.student.name} · {self.created_at:%Y-%m-%d}'

    @property
    def analysis_text(self):
        """학생이 확인한 텍스트를 우선 사용하는 AI 분석용 본문."""
        return self.ocr_corrected_text or self.ocr_raw_text


class CourseNotebookStickyNote(models.Model):
    """학생의 촬영 노트 이미지 위에 올리는 포스트잇 메모."""

    COLOR_CHOICES = [
        ('YELLOW', '노랑'), ('PINK', '분홍'), ('BLUE', '파랑'), ('GREEN', '초록'),
    ]
    page = models.ForeignKey(
        CourseNotebookPage, on_delete=models.CASCADE,
        related_name='sticky_notes', verbose_name='노트 페이지',
    )
    content = models.TextField(blank=True, max_length=1000, verbose_name='메모')
    x = models.DecimalField(max_digits=5, decimal_places=2, default=8, verbose_name='X 위치(%)')
    y = models.DecimalField(max_digits=5, decimal_places=2, default=8, verbose_name='Y 위치(%)')
    width = models.DecimalField(max_digits=5, decimal_places=2, default=32, verbose_name='너비(%)')
    height = models.DecimalField(max_digits=5, decimal_places=2, default=24, verbose_name='높이(%)')
    color = models.CharField(max_length=10, choices=COLOR_CHOICES, default='YELLOW')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['created_at', 'id']
        verbose_name = '수업 노트 포스트잇'
        verbose_name_plural = '수업 노트 포스트잇 목록'

    def __str__(self):
        return f'{self.page} · {self.content[:30]}'

# AI 분석 결과 모델 (다중 결과 지원)
class AnalysisResult(models.Model):
    answer = models.ForeignKey('Answer', on_delete=models.CASCADE, related_name='analysis_results')
    result_content = models.TextField(verbose_name="AI 분석 결과")
    prompt_system = models.TextField(verbose_name="사용된 프롬프트")
    temperature = models.FloatField(default=0.7, verbose_name="창의성 온도")
    ai_model = models.CharField(max_length=50, default='gemini-2.0-flash', verbose_name="AI 모델")
    work_name = models.TextField(null=True, blank=True, verbose_name="분석 작업명")
    batch_id = models.CharField(max_length=50, null=True, blank=True, verbose_name="분석 세션 ID")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="분석 생성일")
    
    class Meta:
        verbose_name = "AI 분석 결과"
        verbose_name_plural = "AI 분석 결과 목록"
        ordering = ['-created_at']
    
    def __str__(self):
        created_at = timezone.localtime(self.created_at)
        return f"{self.answer.student.name} - {created_at.strftime('%Y-%m-%d %H:%M')}"


class FeedbackResult(models.Model):
    """학생 답안을 기반으로 생성하고 교사가 최종 확정한 작업 기록입니다."""

    class TaskType(models.TextChoices):
        GRADING = 'grading', '채점/분석'
        FEEDBACK = 'feedback', '피드백'
        REWRITE = 'rewrite', '고쳐쓰기'
        RELAY = 'relay', '릴레이쓰기'

    student = models.ForeignKey(
        'accounts.Student', on_delete=models.CASCADE, related_name='feedback_results', verbose_name='학생'
    )
    activity = models.ForeignKey(
        Activity, on_delete=models.CASCADE, related_name='feedback_results', verbose_name='활동'
    )
    answer = models.ForeignKey(
        'Answer', on_delete=models.CASCADE, related_name='feedback_results', verbose_name='원본 답안'
    )
    answer_revision = models.ForeignKey(
        'AnswerSubmissionRevision',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='feedback_results',
        verbose_name='기준 답안 버전',
    )
    source_session = models.OneToOneField(
        'FeedbackSession',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='final_result',
        verbose_name='원본 피드백 작업 세션',
    )
    task_type = models.CharField(
        max_length=20, choices=TaskType.choices, default=TaskType.FEEDBACK, verbose_name='작업 유형'
    )
    feedback_title = models.TextField(max_length=150, blank=True, verbose_name='작업 제목')
    feedback_content = models.TextField(verbose_name='AI 피드백 본문')
    persona_used = models.JSONField(default=dict, blank=True, verbose_name='사용된 페르소나/어조 정보')
    is_rewrite_assigned = models.BooleanField(default=False, verbose_name='고쳐쓰기 과제 배부 여부')
    is_published = models.BooleanField(default=False, verbose_name='학생 공개 여부')
    published_at = models.DateTimeField(null=True, blank=True, verbose_name='학생 공개 일시')
    is_read = models.BooleanField(default=False, verbose_name='학생 열람 여부')
    read_at = models.DateTimeField(null=True, blank=True, verbose_name='학생 최초 열람 일시')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='저장 일시')

    class Meta:
        verbose_name = '학생 답안 작업 기록'
        verbose_name_plural = '학생 답안 작업 기록 목록'
        ordering = ['created_at', 'id']
        indexes = [models.Index(fields=['answer', 'created_at'], name='feedback_answer_idx')]

    @property
    def type_name(self):
        return self.get_task_type_display()

    @property
    def display_title(self):
        return self.feedback_title.strip() if self.feedback_title else self.type_name

    @property
    def is_editable(self):
        """학생에게 공개된 피드백을 학생이 읽기 전까지만 수정할 수 있습니다."""
        return not (self.is_published and self.is_read)

    @property
    def persona_name(self):
        if isinstance(self.persona_used, dict):
            return self.persona_used.get('persona_name', '')
        return str(self.persona_used or '')

    def __str__(self):
        return f'{self.student.name} - {self.display_title}'


class FeedbackSession(models.Model):
    """AI 초안과 교사의 수정 내용을 답안별 버전으로 보관하는 임시 작업 세션입니다."""

    class Status(models.TextChoices):
        DRAFT = 'DRAFT', '임시 저장'
        FINAL = 'FINAL', '최종 저장'

    student = models.ForeignKey(
        'accounts.Student', on_delete=models.CASCADE, related_name='feedback_sessions', verbose_name='학생'
    )
    activity = models.ForeignKey(
        Activity, on_delete=models.CASCADE, related_name='feedback_sessions', verbose_name='활동'
    )
    answer = models.ForeignKey(
        'Answer', on_delete=models.CASCADE, related_name='feedback_sessions', verbose_name='원본 답안'
    )
    answer_revision = models.ForeignKey(
        'AnswerSubmissionRevision',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='feedback_sessions',
        verbose_name='기준 답안 버전',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='feedback_sessions', verbose_name='작성 교사'
    )
    feedback_title = models.TextField(max_length=150, blank=True, verbose_name='피드백 제목')
    content = models.TextField(blank=True, verbose_name='피드백 본문')
    options_snapshot = models.JSONField(default=dict, blank=True, verbose_name='생성 옵션 스냅샷')
    version = models.PositiveIntegerField(verbose_name='버전')
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.DRAFT, verbose_name='저장 상태'
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='생성 일시')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='수정 일시')

    class Meta:
        verbose_name = 'AI 피드백 작업 세션'
        verbose_name_plural = 'AI 피드백 작업 세션 목록'
        ordering = ['-version', '-id']
        constraints = [
            models.UniqueConstraint(fields=['answer', 'version'], name='unique_feedback_session_version')
        ]
        indexes = [models.Index(fields=['answer', '-version'], name='feedback_session_ver_idx')]

    @staticmethod
    def resolve_unique_title(title, existing_titles):
        """기존 제목 목록을 기준으로 기본값과 숫자 접미사를 결정합니다."""
        base_title = (str(title or '').strip() or '피드백')[:150]
        normalized_titles = {
            str(existing_title or '').strip().casefold()
            for existing_title in existing_titles
        }
        if base_title.casefold() not in normalized_titles:
            return base_title

        sequence = 2
        while True:
            suffix = str(sequence)
            candidate = f'{base_title[:150 - len(suffix)].rstrip()}{suffix}'
            if candidate.casefold() not in normalized_titles:
                return candidate
            sequence += 1

    @classmethod
    def make_unique_title(cls, *, answer, created_by, title, exclude_session_id=None):
        """같은 답안의 작업 제목이 겹치면 2부터 증가하는 번호를 붙입니다."""

        sessions = cls.objects.filter(answer=answer, created_by=created_by)
        if exclude_session_id:
            sessions = sessions.exclude(pk=exclude_session_id)
        return cls.resolve_unique_title(
            title,
            sessions.values_list('feedback_title', flat=True),
        )

    def __str__(self):
        return f'{self.student.name} - v{self.version} {self.feedback_title}'

# 다중 파일을 저장하기 위한 모델 (ActivityFile)
class ActivityFile(models.Model):
    class ExtractionStatus(models.TextChoices):
        PENDING = 'PENDING', '추출 대기'
        READY = 'READY', '추출 완료'
        UNSUPPORTED = 'UNSUPPORTED', '미지원 형식'
        ERROR = 'ERROR', '추출 실패'

    # 어떤 활동에 속한 파일인지 연결 (ForeignKey)
    activity = models.ForeignKey(Activity, on_delete=models.CASCADE, related_name='files')
    file = models.FileField(upload_to='activity_files/%Y/%m/%d/', verbose_name="첨부파일")
    created_at = models.DateTimeField(auto_now_add=True)
    content_hash = models.CharField(max_length=64, blank=True, db_index=True, verbose_name='파일 해시')
    extraction_status = models.CharField(
        max_length=16,
        choices=ExtractionStatus.choices,
        default=ExtractionStatus.PENDING,
        verbose_name='텍스트 추출 상태',
    )
    extracted_text = models.TextField(blank=True, verbose_name='추출 텍스트')
    extracted_char_count = models.PositiveIntegerField(default=0, verbose_name='추출 글자 수')
    extracted_at = models.DateTimeField(null=True, blank=True, verbose_name='추출 일시')
    extraction_error = models.CharField(max_length=500, blank=True, verbose_name='추출 오류')

    # 파일명만 추출하는 프로퍼티 (기존 Activity에 있던 로직을 여기로 이동)
    @property
    def filename(self):
        if self.file:
            return os.path.basename(self.file.name)
        return ""

    class Meta:
        verbose_name = "평가/활동 첨부파일"
        verbose_name_plural = "평가/활동 첨부파일 목록"


class ActivityAnalysisContext(models.Model):
    """활동 공통 자료를 학생별 분석에서 재사용하기 위한 캐시입니다."""

    activity = models.OneToOneField(
        Activity,
        on_delete=models.CASCADE,
        related_name='analysis_context_cache',
        verbose_name='활동',
    )
    source_fingerprint = models.CharField(max_length=64, db_index=True, verbose_name='원본 지문')
    structured_context = models.TextField(blank=True, verbose_name='구조화된 활동 컨텍스트')
    summary_text = models.TextField(blank=True, verbose_name='AI 분석용 요약본')
    summary_model = models.CharField(max_length=50, blank=True, verbose_name='요약 모델')
    summary_usage = models.JSONField(default=dict, blank=True, verbose_name='요약 토큰 사용량')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='생성 일시')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='갱신 일시')

    class Meta:
        verbose_name = '활동 AI 컨텍스트 캐시'
        verbose_name_plural = '활동 AI 컨텍스트 캐시 목록'

    def __str__(self):
        return f'{self.activity.title} 분석 컨텍스트'


class AIUsageLog(models.Model):
    class Operation(models.TextChoices):
        ATTACHMENT_OCR = 'ATTACHMENT_OCR', '첨부자료 OCR'
        CONTEXT_SUMMARY = 'CONTEXT_SUMMARY', '활동 자료 요약'
        STUDENT_ANALYSIS = 'STUDENT_ANALYSIS', '학생 답안 분석'

    teacher = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='ai_usage_logs',
        verbose_name='교사',
    )
    activity = models.ForeignKey(
        Activity, on_delete=models.CASCADE, related_name='ai_usage_logs', verbose_name='활동'
    )
    answer = models.ForeignKey(
        'Answer', on_delete=models.SET_NULL, null=True, blank=True, related_name='ai_usage_logs', verbose_name='답안'
    )
    operation = models.CharField(max_length=24, choices=Operation.choices, verbose_name='작업')
    ai_model = models.CharField(max_length=50, verbose_name='AI 모델')
    prompt_tokens = models.PositiveIntegerField(default=0, verbose_name='입력 토큰')
    cached_tokens = models.PositiveIntegerField(default=0, verbose_name='캐시 입력 토큰')
    completion_tokens = models.PositiveIntegerField(default=0, verbose_name='출력 토큰')
    total_tokens = models.PositiveIntegerField(default=0, verbose_name='전체 토큰')
    estimated_cost_usd = models.DecimalField(max_digits=12, decimal_places=6, default=0, verbose_name='예상 비용(USD)')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='사용 일시')

    class Meta:
        verbose_name = 'AI 토큰 사용 기록'
        verbose_name_plural = 'AI 토큰 사용 기록 목록'
        ordering = ['-created_at']
        indexes = [models.Index(fields=['teacher', 'created_at'], name='ai_usage_teacher_idx')]

    def __str__(self):
        return f'{self.teacher} · {self.operation} · {self.total_tokens}'


class ActivityChatRoom(models.Model):
    activity = models.ForeignKey(Activity, on_delete=models.CASCADE, related_name='chat_rooms')
    mode = models.CharField(max_length=8, choices=[('direct', '교사학생 1:1'), ('group', '모둠별')])
    label = models.CharField(max_length=100)
    group_number = models.PositiveIntegerField(default=1)
    members = models.ManyToManyField(Student, related_name='activity_chat_rooms')
    allow_files = models.BooleanField(default=False)
    student_opened_at = models.DateTimeField(null=True, blank=True)
    teacher_visited_at = models.DateTimeField(null=True, blank=True)
    teacher_read_id = models.PositiveBigIntegerField(default=0)
    student_message_limit = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(999)],
        verbose_name='학생별 채팅 허용 횟수',
    )
    archived = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)


class StudentChatRead(models.Model):
    room = models.ForeignKey(ActivityChatRoom, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    last_read_id = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['room', 'user'], name='student_room_read')]


class ActivityChatMessage(models.Model):
    room = models.ForeignKey(ActivityChatRoom, on_delete=models.CASCADE, related_name='messages')
    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    author_label = models.CharField(max_length=100)
    body = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    filename = models.CharField(max_length=180, blank=True)
    # 공개 MEDIA_URL로 접근할 수 없도록 권한을 검사하는 뷰에서만 제공한다.
    attachment = models.BinaryField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=['room', 'id'], name='chat_room_cursor')]
