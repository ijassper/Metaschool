from django.urls import path
from django.views.generic import RedirectView

# 와일드카드 임포트 전략 - 도메인별 깔끔한 정리
from .views.main_views import *
from .views.manage_views import *
from .views.exam_views import *
from .views.result_views import *
from .views.ai_views import *
from .views.export_views import *
from .views.typing_views import *
from .views.proctor_replay_views import proctor_replay, proctor_recording, proctor_download, proctor_delete_recording, proctor_bulk_delete_recordings, proctor_save_review, proctor_review_csv
from .views.course_notebook_views import (
    course_notebook_create, course_notebook_delete, course_notebook_list, course_notebook_period_review, course_notebook_update, student_course_notebook,
    course_notebook_submission_status, course_notebook_teacher_ocr_preview,
    course_notebook_teacher_google_ocr_preview, course_notebook_teacher_ai_ocr_preview, course_notebook_student_status,
    course_notebook_teacher_page, course_notebook_teacher_page_edit, course_notebook_teacher_pdf, student_course_notebook_availability,
    student_course_notebook_page, student_course_notebook_page_edit, student_course_notebook_reorder, course_notebook_page_process,
    course_notebook_page_text_update, course_notebook_archive_pdf,
    course_notebook_page_archive_process,
    course_notebook_sticky_create, course_notebook_sticky_update,
)
from .views.attendance_views import (
    attendance_folder_create, attendance_folder_detail, attendance_folder_list, attendance_folder_update,
    attendance_guardian_complete, attendance_guardian_report, attendance_guardian_sign, attendance_report_confirm, attendance_report_unconfirm,
    attendance_report_guardian_invite, attendance_report_print, attendance_report_teacher_create, attendance_report_teacher_delete, attendance_report_teacher_edit,
    student_attendance_list, student_attendance_report,
    student_attendance_report_delete,
)

from .views import chat_views

urlpatterns = [
    path('chat/room/<int:room_id>/unread/', chat_views.student_unread, name='student_unread'),
    path('chat/unread/', chat_views.chat_unread, name='chat_unread'),
    path('chat/room/<int:room_id>/read/<int:message_id>/', chat_views.chat_read, name='chat_read'),
    path('chat/activity/<int:activity_id>/', chat_views.chat_history, name='chat_history'),
    path('chat/room/<int:room_id>/', chat_views.chat_messages, name='chat_messages'),
    path('chat/room/<int:room_id>/file/<int:message_id>/', chat_views.chat_attachment, name='chat_attachment'),
    path('attendance/', attendance_folder_list, name='attendance_folder_list'),
    path('attendance/create/', attendance_folder_create, name='attendance_folder_create'),
    path('attendance/<int:folder_id>/edit/', attendance_folder_update, name='attendance_folder_update'),
    path('attendance/<int:folder_id>/', attendance_folder_detail, name='attendance_folder_detail'),
    path('attendance/student/list/', student_attendance_list, name='student_attendance_list'),
    path('attendance/<int:folder_id>/student/', student_attendance_report, name='student_attendance_report'),
    path('attendance/<int:folder_id>/teacher/new/', attendance_report_teacher_create, name='attendance_report_teacher_create'),
    path('attendance/reports/<int:report_id>/delete/', student_attendance_report_delete, name='student_attendance_report_delete'),
    path('attendance/reports/<int:report_id>/print/', attendance_report_print, name='attendance_report_print'),
    path('attendance/reports/<int:report_id>/teacher-edit/', attendance_report_teacher_edit, name='attendance_report_teacher_edit'),
    path('attendance/reports/<int:report_id>/teacher-delete/', attendance_report_teacher_delete, name='attendance_report_teacher_delete'),
    path('attendance/reports/<int:report_id>/guardian-invite/', attendance_report_guardian_invite, name='attendance_report_guardian_invite'),
    path('attendance/reports/<int:report_id>/confirm/', attendance_report_confirm, name='attendance_report_confirm'),
    path('attendance/reports/<int:report_id>/unconfirm/', attendance_report_unconfirm, name='attendance_report_unconfirm'),
    path('attendance/guardian/complete/', attendance_guardian_complete, name='attendance_guardian_complete'),
    path('attendance/guardian/<str:token>/report/', attendance_guardian_report, name='attendance_guardian_report'),
    path('attendance/guardian/<str:token>/', attendance_guardian_sign, name='attendance_guardian_sign'),
    path('course-notebooks/', course_notebook_list, name='course_notebook_list'),
    path('course-notebooks/period-review/', course_notebook_period_review, name='course_notebook_period_review'),
    path('course-notebooks/create/', course_notebook_create, name='course_notebook_create'),
    path('course-notebooks/<int:notebook_id>/edit/', course_notebook_update, name='course_notebook_update'),
    path('course-notebooks/<int:notebook_id>/delete/', course_notebook_delete, name='course_notebook_delete'),
    path('course-notebooks/<int:notebook_id>/submissions/', course_notebook_submission_status, name='course_notebook_submission_status'),
    path('course-notebooks/<int:notebook_id>/submissions/ocr-preview/', course_notebook_teacher_ocr_preview, name='course_notebook_teacher_ocr_preview'),
    path('course-notebooks/<int:notebook_id>/submissions/google-ocr-preview/', course_notebook_teacher_google_ocr_preview, name='course_notebook_teacher_google_ocr_preview'),
    path('course-notebooks/<int:notebook_id>/submissions/ai-ocr-preview/', course_notebook_teacher_ai_ocr_preview, name='course_notebook_teacher_ai_ocr_preview'),
    path('course-notebooks/<int:notebook_id>/submissions/<int:student_id>/', course_notebook_student_status, name='course_notebook_student_status'),
    path('course-notebooks/<int:notebook_id>/submissions/<int:student_id>/pages/<int:page_id>/', course_notebook_teacher_page, name='course_notebook_teacher_page'),
    path('course-notebooks/<int:notebook_id>/submissions/<int:student_id>/pages/<int:page_id>/edit/', course_notebook_teacher_page_edit, name='course_notebook_teacher_page_edit'),
    path('course-notebooks/<int:notebook_id>/submissions/<int:student_id>/download.pdf', course_notebook_teacher_pdf, name='course_notebook_teacher_pdf'),
    path('course-notebooks/<int:notebook_id>/student/', student_course_notebook, name='student_course_notebook'),
    path('course-notebooks/<int:notebook_id>/student/reorder/', student_course_notebook_reorder, name='student_course_notebook_reorder'),
    path('course-notebooks/<int:notebook_id>/availability/', student_course_notebook_availability, name='student_course_notebook_availability'),
    path('course-notebook-pages/<int:page_id>/', student_course_notebook_page, name='student_course_notebook_page'),
    path('course-notebook-pages/<int:page_id>/edit/', student_course_notebook_page_edit, name='student_course_notebook_page_edit'),
    path('course-notebook-pages/<int:page_id>/process/', course_notebook_page_process, name='course_notebook_page_process'),
    path('course-notebook-pages/<int:page_id>/text/', course_notebook_page_text_update, name='course_notebook_page_text_update'),
    path('course-notebook-pages/<int:page_id>/archive-process/', course_notebook_page_archive_process, name='course_notebook_page_archive_process'),
    path('course-notebooks/<int:notebook_id>/archive.pdf', course_notebook_archive_pdf, name='course_notebook_archive_pdf'),
    path('course-notebook-pages/<int:page_id>/sticky-notes/', course_notebook_sticky_create, name='course_notebook_sticky_create'),
    path('course-notebook-sticky-notes/<int:note_id>/', course_notebook_sticky_update, name='course_notebook_sticky_update'),
    path('result/<int:activity_id>/proctor/replay/', proctor_replay, name='proctor_replay'),
    path('result/<int:activity_id>/proctor/recording/<int:student_id>/', proctor_recording, name='proctor_recording'),
    path('result/<int:activity_id>/proctor/download/<int:student_id>/', proctor_download, name='proctor_download'),
    path('result/<int:activity_id>/proctor/delete/<int:student_id>/', proctor_delete_recording, name='proctor_delete_recording'),
    path('result/<int:activity_id>/proctor/delete-selected/', proctor_bulk_delete_recordings, name='proctor_bulk_delete_recordings'),
    path('result/<int:activity_id>/proctor/review/<int:student_id>/', proctor_save_review, name='proctor_save_review'),
    path('result/<int:activity_id>/proctor/review-report.csv', proctor_review_csv, name='proctor_review_csv'),
    # 이전 북마크 호환: 실제 관리 기능과 권한 검사는 accounts 시스템 설정 센터에서 처리합니다.
    path('personas/', RedirectView.as_view(pattern_name='persona_list', permanent=False)),
    path('personas/create/', RedirectView.as_view(pattern_name='persona_create', permanent=False)),
    path('personas/<int:persona_id>/edit/', RedirectView.as_view(pattern_name='persona_update', permanent=False)),

    # 1. 공통 및 목록 (main_views)
    path('find-account/', find_account, name='find_account'), 
    path('list/', unified_list, name='unified_list'),
    path('get-menu-items/', get_menu_items, name='get_menu_items'),
    path('creative/', creative_list, name='creative_list'),
    path('detail/<int:activity_id>/', activity_detail, name='activity_detail'),
    path('creative/<int:pk>/', creative_detail, name='creative_detail'),

    # 2. 생성/수정/삭제 (manage_views)
    path('create/', unified_create, name='unified_create'),
    path('update/<int:activity_id>/', unified_update, name='unified_update'),
    path('delete/<int:activity_id>/', unified_delete, name='unified_delete'),
    path('toggle/<int:activity_id>/', toggle_activity_status, name='toggle_activity_status'),
    path('creative/create/', creative_create, name='creative_create'),
    path('creative/<int:pk>/edit/', creative_update, name='creative_update'),
    path('creative/<int:pk>/delete/', creative_delete, name='creative_delete'),

    # 3. 학생 응시 및 보안 (exam_views)
    path('pdf-viewer/', pdf_viewer, name='pdf_viewer'),
    path('take/<int:activity_id>/', take_test, name='take_test'),
    path('student/result/<int:activity_id>/', student_result_detail, name='student_result_detail'),
    path('student/result/<int:activity_id>/edit/', update_submitted_answer, name='update_submitted_answer'),
    path('student/result/<int:activity_id>/rewrite/', submit_answer_rewrite, name='submit_answer_rewrite'),
    path('student/result/<int:activity_id>/rewrite/draft/', save_answer_rewrite_draft, name='save_answer_rewrite_draft'),
    path('student/result/<int:activity_id>/read/', mark_activity_feedback_read, name='mark_activity_feedback_read'),
    path('take/<int:activity_id>/opened/', mark_activity_opened, name='mark_activity_opened'),
    path('take/<int:activity_id>/draft/', save_answer_draft, name='save_answer_draft'),
    path('take/<int:activity_id>/start/', start_exam, name='start_exam'),
    path('take/<int:activity_id>/re-enter/', re_enter_exam, name='re_enter_exam'),
    path('api/log/', log_activity, name='log_activity'),
    path('api/update-absence/', update_absence, name='update_absence'),

    # 4. 결과 및 답안 관리 (result_views)
    path('result/<int:activity_id>/', activity_result, name='activity_result'),
    path('answer/detail/<int:answer_id>/', answer_detail, name='answer_detail'),
    path('answer/delete/<int:answer_id>/', answer_delete, name='answer_delete'),
    path('answer/note/<int:activity_id>/<int:student_id>/', save_note, name='save_note'),

    # 5. AI 분석 (ai_views)
    path('analysis/<int:activity_id>/', activity_analysis, name='activity_analysis'),
    path('analysis/all/', integrated_analysis, name='integrated_analysis'),
    path('analysis-work/<int:activity_id>/', activity_analysis_work, name='activity_analysis_work'),
    path('api/get-or-create-batch/', get_or_create_batch, name='get_or_create_batch'),
    path('take/<int:activity_id>/draft/', save_answer_draft, name='save_answer_draft'),
    path('take/<int:activity_id>/proctor-snapshot/', upload_proctor_snapshot, name='upload_proctor_snapshot'),
    path('take/<int:activity_id>/proctor-event/', report_proctor_event, name='report_proctor_event'),
    path('take/<int:activity_id>/draft-revisions/', draft_revision_list, name='draft_revision_list'),
    path(
        'take/<int:activity_id>/draft-revisions/<int:revision_id>/',
        draft_revision_detail,
        name='draft_revision_detail',
    ),
    path('take/<int:activity_id>/start/', start_exam, name='start_exam'),
    path('take/<int:activity_id>/re-enter/', re_enter_exam, name='re_enter_exam'),
    path('take/<int:activity_id>/typing/analyze/', analyze_typing_result, name='analyze_typing_result'),
    path('api/log/', log_activity, name='log_activity'),
    path('api/update-absence/', update_absence, name='update_absence'),

    # 4. 결과 및 답안 관리 (result_views)
    # 비공개 Side-Peek 테스트용
    path(
        'result/test/<int:activity_id>/',
        activity_result,
        {'template_name': 'activities/activity_result_test.html'},
        name='activity_result_test',
    ),
    path('result/<int:activity_id>/', activity_result, name='activity_result'),
    path('result/<int:activity_id>/proctor/', proctor_monitor, name='proctor_monitor'),
    path(
        'result/<int:activity_id>/draft-preview/<int:student_id>/',
        activity_draft_preview,
        name='activity_draft_preview',
    ),
    path('result/<int:activity_id>/proctor/feed/', proctor_feed, name='proctor_feed'),
    path('result/<int:activity_id>/proctor/capture-toggle/', proctor_capture_toggle, name='proctor_capture_toggle'),
    path('result/proctor/snapshot/<int:snapshot_id>/', proctor_snapshot_image, name='proctor_snapshot_image'),
    path('answer/detail/<int:answer_id>/', answer_detail, name='answer_detail'),
    path('answer/<int:answer_id>/print-data/', answer_print_data, name='answer_print_data'),
    path('answer/<int:answer_id>/score/', update_answer_score, name='update_answer_score'),
    path(
        'result/<int:activity_id>/student/<int:student_id>/score/',
        update_student_score,
        name='update_student_score',
    ),
    path('answer/detail/<int:answer_id>/feedback/save/', save_feedback_result, name='save_feedback_result'),
    path('feedback/<int:feedback_id>/update/', update_feedback_result, name='update_feedback_result'),
    path('feedback/<int:feedback_id>/rewrite-assignment/', update_feedback_rewrite_assignment, name='update_feedback_rewrite_assignment'),
    path('feedback/<int:feedback_id>/publish/', publish_feedback_result, name='publish_feedback_result'),
    path('answer/detail/<int:answer_id>/feedback-sessions/<int:session_id>/', feedback_session_detail, name='feedback_session_detail'),
    path('answer/detail/<int:answer_id>/feedback-sessions/<int:session_id>/save/', save_feedback_session, name='save_feedback_session'),
    path('answer/delete/<int:answer_id>/', answer_delete, name='answer_delete'),
    path('answer/note/<int:activity_id>/<int:student_id>/', save_note, name='save_note'),

    # 5. AI 분석 (ai_views)
    path('analysis/<int:activity_id>/', activity_analysis, name='activity_analysis'),
    path('analysis/all/', integrated_analysis, name='integrated_analysis'),
    path('analysis-work/<int:activity_id>/', activity_analysis_work, name='activity_analysis_work'),
    path('api/get-or-create-batch/', get_or_create_batch, name='get_or_create_batch'),
    path('api/process-db-row/', api_process_db_row, name='api_process_db_row'),

    # 6. 내보내기 (export_views)
    path('submission/export/<int:activity_id>/', submission_export_excel, name='submission_export_excel'),
    path('submission/export-docx/<int:activity_id>/', export_answer_sheets_docx, name='export_answer_sheets_docx'),
    path('submission/preview-excel/<int:activity_id>/', preview_answer_sheets_excel, name='preview_answer_sheets_excel'),
    path('submission/preview-docx/<int:activity_id>/', preview_answer_sheets_docx, name='preview_answer_sheets_docx'),
    path('submission/print/<int:activity_id>/', print_answer_sheets, name='print_answer_sheets'),
    path('analysis/export/<int:activity_id>/', analysis_export_excel, name='analysis_export_excel'),
    path('activities/transcription/', unified_create, name='transcription'),
    path('activities/typing/', unified_create, name='typing'),
]
