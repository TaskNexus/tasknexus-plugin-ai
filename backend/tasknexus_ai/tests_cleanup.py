from datetime import timedelta
from types import SimpleNamespace

from django.test import TestCase

from time_utils.utils import now
from users.models import User

from .cleanup import (
    execute_agent_runs,
    execute_chat_sessions,
    handle_task_deleted,
    preview_agent_runs,
    preview_chat_sessions,
)
from .models import AgentRun, AgentRunEvent, ChatSession, PipelineNodeSession


class AiCleanupTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="ai_cleanup_user", password="secret")

    def test_on_task_deleted_cascades_pipeline_node_session_and_pipeline_chat(self):
        pipeline_chat = ChatSession.objects.create(
            user=self.user,
            project_id=1,
            agent_id="claude",
            source="pipeline",
            title="Pipeline Chat",
        )
        PipelineNodeSession.objects.create(
            project_id=1,
            task_id=99,
            root_pipeline_id="pipe_99",
            backend_node_id="node_1",
            session=pipeline_chat,
            state=PipelineNodeSession.STATE_COMPLETED,
        )
        active_chat = ChatSession.objects.create(
            user=self.user,
            project_id=1,
            agent_id="claude",
            source="pipeline",
            title="Active Pipeline Chat",
        )
        PipelineNodeSession.objects.create(
            project_id=1,
            task_id=99,
            root_pipeline_id="pipe_99",
            backend_node_id="node_2",
            session=active_chat,
            state=PipelineNodeSession.STATE_RUNNING,
        )

        removed = handle_task_deleted(SimpleNamespace(id=99, pipeline_id="pipe_99"))
        self.assertEqual(removed, 1)
        self.assertFalse(ChatSession.objects.filter(id=pipeline_chat.id).exists())
        self.assertTrue(ChatSession.objects.filter(id=active_chat.id).exists())

    def test_agent_runs_and_chat_sessions_cleanup_respect_active_guards(self):
        old_time = now() - timedelta(days=200)
        old_session = ChatSession.objects.create(
            user=self.user,
            project_id=1,
            agent_id="claude",
            source="web",
            title="Old Chat",
        )
        ChatSession.objects.filter(id=old_session.id).update(updated_at=old_time)

        old_run = AgentRun.objects.create(
            session=old_session,
            user=self.user,
            project_id=1,
            agent_id="claude",
            provider="anthropic",
            status=AgentRun.STATUS_SUCCEEDED,
            finished_at=old_time,
        )
        AgentRunEvent.objects.create(run=old_run, seq=1, type="delta", payload={})

        active_session = ChatSession.objects.create(
            user=self.user,
            project_id=1,
            agent_id="claude",
            source="web",
            title="Active Chat",
        )
        ChatSession.objects.filter(id=active_session.id).update(updated_at=old_time)
        AgentRun.objects.create(
            session=active_session,
            user=self.user,
            project_id=1,
            agent_id="claude",
            provider="anthropic",
            status=AgentRun.STATUS_RUNNING,
        )

        run_preview = preview_agent_runs(60, 0, 100)
        self.assertEqual(run_preview.deleted_count, 1)
        run_result = execute_agent_runs(60, 0, 50, 100)
        self.assertEqual(run_result.deleted_count, 1)
        self.assertFalse(AgentRun.objects.filter(id=old_run.id).exists())
        self.assertEqual(AgentRunEvent.objects.count(), 0)

        session_preview = preview_chat_sessions(180, 0, 100)
        self.assertEqual(session_preview.deleted_count, 1)
        self.assertEqual(session_preview.skipped_count, 1)
        session_result = execute_chat_sessions(180, 0, 50, 100)
        self.assertEqual(session_result.deleted_count, 1)
        self.assertFalse(ChatSession.objects.filter(id=old_session.id).exists())
        self.assertTrue(ChatSession.objects.filter(id=active_session.id).exists())
