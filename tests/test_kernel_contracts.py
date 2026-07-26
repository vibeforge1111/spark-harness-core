from __future__ import annotations

import json
import sys
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from spark_harness_core import HarnessKernel, SchemaValidationError, artifact_ref, bound_ledger_row, evidence_ref, governed_turn
from spark_harness_core.governor_signature import sign_governor_decision
from spark_harness_core.legacy_turn_intent import (
    authorize_legacy_tool_call,
    authorize_tool_call,
    authorize_vnext_tool_call,
    build_vnext_action_intent_envelope,
    build_vnext_tool_intent_envelope,
    finalize_legacy_tool_call_ledger,
    parse_turn_intent_envelope,
    verify_governor_tool_authority,
)
from spark_harness_core.cli import _parse_category_score, _parse_gate, main as cli_main
from spark_harness_core.schemas import check_all_schemas, load_schema, validate_instance


def clone(value: dict) -> dict:
    return json.loads(json.dumps(value))


def sample_component(component_type: str = "middleware") -> dict:
    return {
        "schema_version": "harness-component-v1",
        "component_id": "component:authority-governor",
        "component_type": component_type,
        "owner_repo": "spark-harness-core",
        "path": "src/spark_harness_core/kernel.py",
        "summary": "Authority Governor kernel component.",
        "editable_by_evolution": component_type not in {"verifier", "benchmark", "model_config", "authority_policy"},
        "authority_scope": ["telegram", "cli", "builder"],
        "dependencies": [],
        "tests": ["python3 -m unittest discover -s tests"],
    }


def sample_evidence(kind: str = "test_result") -> dict:
    return evidence_ref(kind, "tests", "Schema regression evidence.", confidence=0.91)


def sample_governor_decision_with_pending_ledger() -> tuple[HarnessKernel, dict]:
    kernel = HarnessKernel(surface="telegram", actor_id_ref="human:test")
    action = kernel.proposed_action(
        capability_id="capability:spawner-ui:spawner.dispatch",
        action_type="launch_mission",
        risk_tier="medium",
        summary="Dispatch a governed mission.",
        args_path="telegram://turns/governed-sdk/actions/spawner.dispatch",
        requires_confirmation=False,
    )
    envelope = kernel.create_envelope(
        selected_move="execute_action",
        intent_summary="User asked Spark to dispatch a mission.",
        raw_turn_summary="Fresh Telegram turn requested mission dispatch.",
        evidence=[evidence_ref("fresh_user_intent", "telegram", "User explicitly requested mission dispatch.")],
        proposed_actions=[action],
        authority_state="executable",
    )
    authorization = kernel.authorize(envelope, action)
    ledger = kernel.record_tool_call(
        envelope=envelope,
        action=action,
        authorization=authorization,
        tool_name="spawner.dispatch",
        status="not_started",
        output_path="spawner://missions/governed-sdk/pending",
        summary="Spawner dispatch authorized and waiting for execution.",
    )
    return kernel, kernel.governor_decision(envelope, authorizations=[authorization], tool_ledgers=[ledger])


def legacy_envelope_payload(*, no_execution: bool = False, can_write_memory: bool = True) -> dict:
    return {
        "schema": "spark.turn_intent.v1",
        "turnId": "turn:test",
        "traceId": "trace:test",
        "surface": "telegram",
        "directive": {
            "mode": "execute" if not no_execution else "answer",
            "noExecution": no_execution,
            "noPublish": True,
            "localOnly": True,
            "explanationOnly": no_execution,
            "quotedOrMetaLanguage": no_execution,
        },
        "selectedIntent": {
            "kind": "memory_action",
            "ownerSystem": "domain-chip-memory",
            "action": "memory.write",
            "confidence": "explicit",
            "requiresConfirmation": False,
            "source": "explicit",
        },
        "sessionScope": {
            "sessionKey": "telegram:dm:chat:user",
            "surface": "telegram",
            "conversationKind": "dm",
            "userRef": "user:test",
            "chatRef": "chat:test",
            "memoryLoadPolicy": "bounded",
            "pendingStateScope": "fresh_turn",
        },
        "toolPolicy": {
            "allowedTools": ["answer.compose", "memory.write"],
            "deniedTools": [],
            "enabledToolsets": ["spark-harness-core", "domain-chip-memory"],
            "mutationClassesAllowed": ["none", "read_only", "writes_memory"],
            "requiresApprovalFor": [],
            "networkPolicy": "none",
            "elevatedAllowed": False,
        },
        "executionPolicy": {
            "canMutateFiles": False,
            "canLaunchMission": False,
            "canWriteMemory": can_write_memory,
            "canDeleteSchedule": False,
            "canCreateChip": False,
            "canPublish": False,
            "canUseExternalNetwork": False,
        },
        "threatDefense": {
            "reasonCodes": [
                "fresh_user_turn_is_authority",
                "telegram_memory_adapter_explicit_intent",
            ]
        },
    }


class KernelContractTests(unittest.TestCase):
    def test_all_schema_documents_are_valid(self) -> None:
        check_all_schemas()
        self.assertEqual(load_schema("turn-intent-envelope-vnext")["$id"], "https://spark.local/schemas/turn-intent-envelope-vnext.schema.json")

    def test_chat_envelope_handles_action_words_without_tool_authority(self) -> None:
        kernel = HarnessKernel(surface="telegram")
        envelope = kernel.create_envelope(
            selected_move="chat_explain",
            intent_summary="User is discussing build and mission routing, not asking Spark to execute.",
            raw_turn_summary="The turn mentions build and mission as bug-report vocabulary.",
            confidence=0.84,
        )
        self.assertEqual(envelope["action_authority"]["state"], "chat_only")
        self.assertEqual(envelope["proposed_actions"], [])

        invalid = clone(envelope)
        invalid["proposed_actions"] = [
            kernel.proposed_action(
                capability_id="capability:spawner",
                action_type="launch_mission",
                risk_tier="medium",
                summary="Incorrectly launch a mission from chat vocabulary.",
                args_path="experience/private/args.json",
                requires_confirmation=True,
            )
        ]
        with self.assertRaises(SchemaValidationError):
            validate_instance("turn-intent-envelope-vnext", invalid)

    def test_execute_action_requires_executable_authority(self) -> None:
        kernel = HarnessKernel(surface="cli")
        action = kernel.proposed_action(
            capability_id="capability:test-command",
            action_type="run_command",
            risk_tier="low",
            summary="Run a safe local schema validation command.",
            args_path="experience/private/validate-args.json",
            requires_confirmation=False,
        )
        envelope = kernel.create_envelope(
            selected_move="execute_action",
            intent_summary="User explicitly asked for schema validation.",
            raw_turn_summary="Run schema validation.",
            proposed_actions=[action],
            authority_state="executable",
            risk_tier="low",
            confidence=0.93,
        )
        self.assertEqual(envelope["selected_move"], "execute_action")
        self.assertEqual(envelope["freshness"]["fresh_user_intent_ref"]["kind"], "fresh_user_intent")

        invalid = clone(envelope)
        invalid["action_authority"]["state"] = "chat_only"
        with self.assertRaises(SchemaValidationError):
            validate_instance("turn-intent-envelope-vnext", invalid)

    def test_explicit_turn_id_roots_envelope_authorization_and_ledger(self) -> None:
        kernel = HarnessKernel(surface="telegram")
        action = kernel.proposed_action(
            capability_id="capability:spawner-ui:spawner.dispatch",
            action_type="launch_mission",
            risk_tier="medium",
            summary="Dispatch a governed mission.",
            args_path="telegram://turns/telegram-edge/actions/spawner.dispatch",
            requires_confirmation=False,
        )
        envelope = kernel.create_envelope(
            selected_move="execute_action",
            intent_summary="User asked Spark to dispatch a mission.",
            raw_turn_summary="Fresh Telegram turn requested mission dispatch.",
            turn_id="turn:telegram-edge",
            evidence=[evidence_ref("fresh_user_intent", "telegram", "User explicitly requested mission dispatch.")],
            proposed_actions=[action],
            authority_state="executable",
            risk_tier="medium",
            confidence=0.93,
        )
        authorization = kernel.authorize(envelope, action)
        ledger = kernel.record_tool_call(
            envelope=envelope,
            action=action,
            authorization=authorization,
            tool_name="spawner.dispatch",
            status="success",
            output_path="spawner://missions/telegram-edge/result",
            summary="Spawner dispatch completed.",
        )

        self.assertEqual(envelope["turn_id"], "turn:telegram-edge")
        self.assertEqual(authorization["turn_id"], "turn:telegram-edge")
        self.assertEqual(ledger["turn_id"], "turn:telegram-edge")

    def test_authorization_interrupts_high_risk_action_without_approval(self) -> None:
        kernel = HarnessKernel(surface="cli")
        action = kernel.proposed_action(
            capability_id="capability:publish",
            action_type="publish",
            risk_tier="high",
            summary="Publish a Spark artifact.",
            args_path="experience/private/publish-args.json",
            requires_confirmation=True,
        )
        envelope = kernel.create_envelope(
            selected_move="execute_action",
            intent_summary="User asked to publish after review.",
            raw_turn_summary="Publish the reviewed artifact.",
            proposed_actions=[action],
            authority_state="executable",
            risk_tier="high",
            confidence=0.9,
        )
        decision = kernel.authorize(envelope, action)
        self.assertEqual(decision["verdict"], "interrupt")
        self.assertTrue(decision["approval"]["required"])

    def test_governor_decision_keeps_chat_only_turns_non_executing(self) -> None:
        kernel = HarnessKernel(surface="telegram")
        envelope = kernel.create_envelope(
            selected_move="chat_explain",
            intent_summary="User is discussing build, memory, and publish as examples.",
            raw_turn_summary="Action words are present as discussion vocabulary.",
            confidence=0.87,
        )
        decision = kernel.governor_decision(envelope)
        self.assertEqual(decision["schema_version"], "governor-decision-v1")
        self.assertEqual(decision["outcome"], "chat_only")
        self.assertFalse(decision["execution_boundary"]["action_authorized"])
        self.assertEqual(decision["execution_boundary"]["action_count"], 0)
        self.assertTrue(decision["execution_boundary"]["legacy_authority_demoted"])
        self.assertEqual(decision["reply_contract"]["style"], "human_conversational")
        self.assertFalse(decision["reply_contract"]["should_interrupt"])

    def test_governor_decision_executes_only_after_authorization(self) -> None:
        kernel = HarnessKernel(surface="cli")
        action = kernel.proposed_action(
            capability_id="capability:schema-validation",
            action_type="run_command",
            risk_tier="low",
            summary="Run local schema validation.",
            args_path="experience/private/validate-args.json",
            requires_confirmation=False,
        )
        envelope = kernel.create_envelope(
            selected_move="execute_action",
            intent_summary="User explicitly asked for schema validation.",
            raw_turn_summary="Run schema validation.",
            proposed_actions=[action],
            authority_state="executable",
            risk_tier="low",
            confidence=0.94,
        )
        authorization = kernel.authorize(envelope, action)
        missing_ledger_decision = kernel.governor_decision(envelope, authorizations=[authorization])
        self.assertEqual(missing_ledger_decision["outcome"], "degrade")
        self.assertFalse(missing_ledger_decision["execution_boundary"]["action_authorized"])
        self.assertIn(
            "governor_missing_tool_ledger_for_authorized_execution",
            missing_ledger_decision["execution_boundary"]["reasons"],
        )

        ledger = kernel.record_tool_call(
            envelope=envelope,
            action=action,
            authorization=authorization,
            tool_name="spark-harness-core.validate",
            status="not_started",
            output_path="experience/private/not-started.json",
            summary="Execution is authorized but not started in this proof.",
        )
        decision = kernel.governor_decision(envelope, authorizations=[authorization], tool_ledgers=[ledger])
        self.assertEqual(decision["outcome"], "execute")
        self.assertTrue(decision["execution_boundary"]["action_authorized"])
        self.assertEqual(decision["execution_boundary"]["authorized_action_count"], 1)
        self.assertEqual(decision["tool_ledgers"][0]["result"]["status"], "not_started")

        invalid = clone(decision)
        invalid["tool_ledgers"] = []
        with self.assertRaises(SchemaValidationError):
            validate_instance("governor-decision-v1", invalid)

    def test_governor_consumer_verifier_enforces_authorization_expiry(self) -> None:
        kernel = HarnessKernel(surface="telegram")
        action = kernel.proposed_action(
            capability_id="capability:domain-chip-memory:memory.write",
            action_type="memory.write",
            risk_tier="low",
            summary="Write an explicit Telegram profile fact.",
            args_path="telegram://turns/req-memory-expiry/actions/memory.write",
            requires_confirmation=False,
        )
        envelope = kernel.create_envelope(
            selected_move="execute_action",
            intent_summary="User explicitly asked Spark to remember a profile fact.",
            raw_turn_summary="Remember the user's favorite color.",
            proposed_actions=[action],
            authority_state="executable",
            risk_tier="low",
            confidence=0.95,
        )
        authorization = kernel.authorize(envelope, action)
        ledger = kernel.record_tool_call(
            envelope=envelope,
            action=action,
            authorization=authorization,
            tool_name="domain-chip-memory.memory.write",
            status="not_started",
            output_path="builder://memory/write/not-started.json",
            summary="Memory write is authorized and waiting to execute.",
        )

        def verify(decision: dict, *, now: str | None = None) -> dict:
            return kernel.verify_governor_execution_authority(
                decision,
                expected_capability_id="capability:domain-chip-memory:memory.write",
                expected_action_type="memory.write",
                tool_name="domain-chip-memory.memory.write",
                now=now,
            )

        expiring = clone(authorization)
        expiring["expires_at"] = "2026-06-09T12:00:00Z"
        decision = kernel.governor_decision(envelope, authorizations=[expiring], tool_ledgers=[ledger])

        fresh = verify(decision, now="2026-06-09T11:00:00Z")
        self.assertTrue(fresh["allowed"])
        self.assertEqual(fresh["reason_codes"], [])

        expired = verify(decision, now="2026-06-09T12:00:00Z")
        self.assertFalse(expired["allowed"])
        self.assertIn("authorization_expired", expired["reason_codes"])

        past = clone(authorization)
        past["expires_at"] = "2000-01-01T00:00:00Z"
        past_decision = kernel.governor_decision(envelope, authorizations=[past], tool_ledgers=[ledger])
        wall_clock_expired = verify(past_decision)
        self.assertFalse(wall_clock_expired["allowed"])
        self.assertIn("authorization_expired", wall_clock_expired["reason_codes"])

        # Schema forbids verdict=allow with approval.status=expired, so the
        # defense-in-depth branch is exercised on the helper directly.
        approval_expired = clone(authorization)
        approval_expired["approval"] = dict(approval_expired["approval"], status="expired")
        self.assertEqual(
            HarnessKernel._authorization_expiry_reason_code(approval_expired),
            "authorization_approval_expired",
        )
        invalid_expiry = clone(authorization)
        invalid_expiry["expires_at"] = "not-a-timestamp"
        self.assertEqual(
            HarnessKernel._authorization_expiry_reason_code(invalid_expiry),
            "authorization_expiry_invalid",
        )

    def test_governor_decision_signature_is_part_of_canonical_contract(self) -> None:
        kernel = HarnessKernel(surface="telegram")
        envelope = kernel.create_envelope(
            selected_move="chat_explain",
            intent_summary="User is discussing a governed action without asking for execution.",
            raw_turn_summary="Discussion-only turn.",
            confidence=0.88,
        )
        decision = kernel.governor_decision(envelope)
        signed = clone(decision)
        signed["signature"] = {
            "schema_version": "governor-decision-signature-v1",
            "alg": "hmac-sha256",
            "key_id": "local",
            "nonce": "nonce:test",
            "created_at": "2026-06-07T00:00:00.000Z",
            "signature": "a" * 64,
        }
        validate_instance("governor-decision-v1", signed)

        malformed = clone(signed)
        malformed["signature"]["signature"] = "not-hex"
        with self.assertRaises(SchemaValidationError):
            validate_instance("governor-decision-v1", malformed)

        extra_field = clone(signed)
        extra_field["signature"]["extra"] = "not allowed"
        with self.assertRaises(SchemaValidationError):
            validate_instance("governor-decision-v1", extra_field)

    def test_governor_consumer_verifier_requires_exact_tool_ledger_binding(self) -> None:
        kernel = HarnessKernel(surface="telegram")
        action = kernel.proposed_action(
            capability_id="capability:domain-chip-memory:memory.write",
            action_type="memory.write",
            risk_tier="low",
            summary="Write an explicit Telegram profile fact.",
            args_path="telegram://turns/req-memory-write/actions/memory.write",
            requires_confirmation=False,
        )
        envelope = kernel.create_envelope(
            selected_move="execute_action",
            intent_summary="User explicitly asked Spark to remember a profile fact.",
            raw_turn_summary="Remember the user's favorite color.",
            proposed_actions=[action],
            authority_state="executable",
            risk_tier="low",
            confidence=0.95,
        )
        authorization = kernel.authorize(envelope, action)
        ledger = kernel.record_tool_call(
            envelope=envelope,
            action=action,
            authorization=authorization,
            tool_name="domain-chip-memory.memory.write",
            status="not_started",
            output_path="builder://memory/write/not-started.json",
            summary="Memory write is authorized and waiting to execute.",
        )
        decision = kernel.governor_decision(envelope, authorizations=[authorization], tool_ledgers=[ledger])

        verified = kernel.verify_governor_execution_authority(
            decision,
            expected_capability_id="capability:domain-chip-memory:memory.write",
            expected_action_type="memory.write",
            tool_name="domain-chip-memory.memory.write",
        )

        self.assertTrue(verified["allowed"])
        self.assertEqual(verified["reason_codes"], [])
        self.assertEqual(verified["action_id"], action["action_id"])
        self.assertEqual(verified["authorization_decision_id"], authorization["decision_id"])
        self.assertEqual(verified["ledger_id"], ledger["ledger_id"])

        copied = clone(decision)
        copied["tool_ledgers"][0]["action_id"] = "action:copied-ledger"
        copied["tool_ledgers"][0]["authorization"]["action_id"] = "action:copied-ledger"
        blocked = kernel.verify_governor_execution_authority(
            copied,
            expected_capability_id="capability:domain-chip-memory:memory.write",
            expected_action_type="memory.write",
            tool_name="domain-chip-memory.memory.write",
        )

        self.assertFalse(blocked["allowed"])
        self.assertIn("governor_missing_matching_tool_ledger", blocked["reason_codes"])

        wrapper_verified = verify_governor_tool_authority(
            decision,
            tool_name="memory.write",
            owner_system="domain-chip-memory",
            mutation_class="writes_memory",
        )
        self.assertTrue(wrapper_verified["allowed"])

        unsigned_with_key = kernel.verify_governor_execution_authority(
            decision,
            expected_capability_id="capability:domain-chip-memory:memory.write",
            expected_action_type="memory.write",
            tool_name="domain-chip-memory.memory.write",
            governor_hmac_key="test-secret",
        )
        self.assertFalse(unsigned_with_key["allowed"])
        self.assertIn("governor_signature_missing", unsigned_with_key["reason_codes"])

        signed = sign_governor_decision(
            decision,
            key="test-secret",
            key_id="local-test",
            nonce="nonce:test-governor",
            created_at="2026-06-07T00:00:00.000Z",
        )
        signed_verified = kernel.verify_governor_execution_authority(
            signed,
            expected_capability_id="capability:domain-chip-memory:memory.write",
            expected_action_type="memory.write",
            tool_name="domain-chip-memory.memory.write",
            governor_hmac_key="test-secret",
            governor_hmac_key_id="local-test",
        )
        self.assertTrue(signed_verified["allowed"])
        self.assertEqual(signed_verified["reason_codes"], [])

        tampered = clone(signed)
        tampered["tool_ledgers"][0]["tool_name"] = "domain-chip-memory.memory.delete"
        tampered_verified = kernel.verify_governor_execution_authority(
            tampered,
            expected_capability_id="capability:domain-chip-memory:memory.write",
            expected_action_type="memory.write",
            tool_name="domain-chip-memory.memory.write",
            governor_hmac_key="test-secret",
            governor_hmac_key_id="local-test",
        )
        self.assertFalse(tampered_verified["allowed"])
        self.assertIn("governor_signature_invalid", tampered_verified["reason_codes"])

        wrapper_signed_verified = verify_governor_tool_authority(
            signed,
            tool_name="memory.write",
            owner_system="domain-chip-memory",
            mutation_class="writes_memory",
            governor_hmac_key="test-secret",
            governor_hmac_key_id="local-test",
        )
        self.assertTrue(wrapper_signed_verified["allowed"])

    def test_allow_authorization_emits_default_expiry_and_expired_decision_denies(self) -> None:
        kernel = HarnessKernel(surface="memory")
        action = kernel.proposed_action(
            capability_id="capability:domain-chip-memory:memory.write",
            action_type="memory.write",
            risk_tier="low",
            summary="Write a memory item.",
            args_path="memory://write.json",
            requires_confirmation=False,
        )
        envelope = kernel.create_envelope(
            selected_move="execute_action",
            intent_summary="User explicitly asked Spark to remember a profile fact.",
            raw_turn_summary="Remember the user's preferred editor.",
            evidence=[evidence_ref("fresh_user_intent", "memory", "User explicitly authorized this memory write.")],
            proposed_actions=[action],
            authority_state="executable",
            risk_tier="low",
            confidence=0.95,
        )
        authorization = kernel.authorize(envelope, action)
        created_at = datetime.fromisoformat(authorization["created_at"].replace("Z", "+00:00"))
        expires_at = datetime.fromisoformat(authorization["expires_at"].replace("Z", "+00:00"))
        self.assertGreaterEqual((expires_at - created_at).total_seconds(), 590)
        self.assertLessEqual((expires_at - created_at).total_seconds(), 610)

        ledger = kernel.record_tool_call(
            envelope=envelope,
            action=action,
            authorization=authorization,
            tool_name="domain-chip-memory.memory.write",
            status="not_started",
            output_path="builder://memory/write/not-started.json",
            summary="Memory write is authorized and waiting to execute.",
        )
        decision = kernel.governor_decision(envelope, authorizations=[authorization], tool_ledgers=[ledger])
        expired = kernel.verify_governor_execution_authority(
            decision,
            expected_capability_id="capability:domain-chip-memory:memory.write",
            expected_action_type="memory.write",
            tool_name="domain-chip-memory.memory.write",
            now=(expires_at + timedelta(seconds=1)).astimezone(UTC).isoformat().replace("+00:00", "Z"),
        )
        self.assertFalse(expired["allowed"])
        self.assertIn("authorization_expired", expired["reason_codes"])

    def test_authorization_expiry_can_be_explicitly_omitted(self) -> None:
        kernel = HarnessKernel(surface="memory")
        action = kernel.proposed_action(
            capability_id="capability:domain-chip-memory:memory.write",
            action_type="memory.write",
            risk_tier="low",
            summary="Write a memory item.",
            args_path="memory://write.json",
            requires_confirmation=False,
        )
        envelope = kernel.create_envelope(
            selected_move="execute_action",
            intent_summary="User explicitly asked Spark to remember a profile fact.",
            raw_turn_summary="Remember the user's preferred editor.",
            evidence=[evidence_ref("fresh_user_intent", "memory", "User explicitly authorized this memory write.")],
            proposed_actions=[action],
            authority_state="executable",
        )
        authorization = kernel.authorize(envelope, action, ttl_seconds=None)
        self.assertNotIn("expires_at", authorization)

    def test_authority_binding_ref_evidence_is_schema_valid(self) -> None:
        kernel = HarnessKernel(surface="memory")
        fresh = evidence_ref("fresh_user_intent", "memory", "User explicitly authorized this memory write.")
        ref = evidence_ref(
            "authority_binding_ref",
            "domain-chip-memory",
            "spark-researcher.memory.working:C:/tmp/spark-runtime",
        )
        envelope = kernel.create_envelope(
            selected_move="execute_action",
            intent_summary="User explicitly authorized a bound memory write.",
            raw_turn_summary="Remember this project preference.",
            evidence=[fresh, ref],
            proposed_actions=[
                kernel.proposed_action(
                    capability_id="capability:domain-chip-memory:memory.write",
                    action_type="memory.write",
                    risk_tier="low",
                    summary="Write a bound memory item.",
                    args_path="memory://working.json",
                    requires_confirmation=False,
                )
            ],
            authority_state="executable",
            risk_tier="low",
            confidence=0.95,
        )
        self.assertEqual(envelope["evidence"][1]["kind"], "authority_binding_ref")

    def test_governor_decision_interrupts_high_risk_actions(self) -> None:
        kernel = HarnessKernel(surface="telegram")
        action = kernel.proposed_action(
            capability_id="capability:publish",
            action_type="publish",
            risk_tier="high",
            summary="Publish a reviewed Spark release.",
            args_path="experience/private/publish-args.json",
            requires_confirmation=True,
        )
        envelope = kernel.create_envelope(
            selected_move="confirm_action",
            intent_summary="User appears to request a publish action.",
            raw_turn_summary="Publish the reviewed Spark release.",
            proposed_actions=[action],
            authority_state="confirmation_required",
            risk_tier="high",
            confidence=0.9,
            requires_human_confirmation=True,
        )
        authorization = kernel.authorize(envelope, action)
        decision = kernel.governor_decision(envelope, authorizations=[authorization])
        self.assertEqual(decision["outcome"], "interrupt")
        self.assertFalse(decision["execution_boundary"]["action_authorized"])
        self.assertTrue(decision["execution_boundary"]["requires_human_confirmation"])
        self.assertTrue(decision["reply_contract"]["should_interrupt"])

    def test_authorization_sets_browser_action_restrictions_from_confirmation_boundary(self) -> None:
        kernel = HarnessKernel(surface="cli")
        read_action = kernel.proposed_action(
            capability_id="capability:browser-use",
            action_type="browser_action",
            risk_tier="read",
            summary="Open a page and read visible state.",
            args_path="experience/private/browser-read-args.json",
            requires_confirmation=False,
        )
        read_envelope = kernel.create_envelope(
            selected_move="execute_action",
            intent_summary="User explicitly asked Spark CLI to inspect a page.",
            raw_turn_summary="spark browser-use open https://example.com",
            proposed_actions=[read_action],
            authority_state="executable",
            risk_tier="read",
            confidence=0.95,
        )
        read_decision = kernel.authorize(read_envelope, read_action)
        self.assertTrue(read_decision["restrictions"]["network_allowed"])
        self.assertFalse(read_decision["restrictions"]["write_allowed"])

        task_action = kernel.proposed_action(
            capability_id="capability:browser-use",
            action_type="browser_action",
            risk_tier="high",
            summary="Run a browser agent task that may interact with a page.",
            args_path="experience/private/browser-task-args.json",
            requires_confirmation=True,
        )
        task_envelope = kernel.create_envelope(
            selected_move="execute_action",
            intent_summary="User explicitly asked Spark CLI to run a browser-use agent task.",
            raw_turn_summary="spark browser-use task review the page",
            proposed_actions=[task_action],
            authority_state="executable",
            risk_tier="high",
            confidence=0.96,
        )
        task_decision = kernel.authorize(
            task_envelope,
            task_action,
            approval_ref=sample_evidence("human_confirmation"),
        )
        self.assertEqual(task_decision["verdict"], "allow")
        self.assertTrue(task_decision["restrictions"]["network_allowed"])
        self.assertTrue(task_decision["restrictions"]["write_allowed"])

    def test_tool_ledger_requires_authorized_lifecycle(self) -> None:
        kernel = HarnessKernel(surface="cli")
        action = kernel.proposed_action(
            capability_id="capability:schema-validation",
            action_type="run_command",
            risk_tier="low",
            summary="Run unit tests.",
            args_path="experience/private/test-args.json",
            requires_confirmation=False,
        )
        envelope = kernel.create_envelope(
            selected_move="execute_action",
            intent_summary="User asked to validate the kernel.",
            raw_turn_summary="Run tests.",
            proposed_actions=[action],
            authority_state="executable",
            risk_tier="low",
            confidence=0.95,
        )
        decision = kernel.authorize(envelope, action)
        ledger = kernel.record_tool_call(
            envelope=envelope,
            action=action,
            authorization=decision,
            tool_name="python3 -m unittest",
            status="success",
            output_path="experience/private/unittest-output.txt",
            summary="Unit tests passed.",
        )
        self.assertEqual(ledger["result"]["status"], "success")

        stale_decision = clone(decision)
        stale_decision["action_id"] = "action:copied-stale-authorization"
        with self.assertRaisesRegex(ValueError, "authorization does not match proposed action"):
            kernel.record_tool_call(
                envelope=envelope,
                action=action,
                authorization=stale_decision,
                tool_name="python3 -m unittest",
                status="success",
                output_path="experience/private/unittest-output.txt",
                summary="Copied authorization must not be accepted.",
            )

        copied_ledger = clone(ledger)
        copied_ledger["action_id"] = "action:copied-stale-ledger"
        with self.assertRaisesRegex(ValueError, "tool ledger authorization binding mismatch"):
            kernel.finalize_tool_call_ledger(
                copied_ledger,
                status="success",
                output_path="experience/private/copied-ledger-output.txt",
                summary="Copied ledger must not finalize as execution proof.",
            )

    def test_authorize_denies_action_not_in_envelope(self) -> None:
        kernel = HarnessKernel(surface="cli")
        proposed = kernel.proposed_action(
            capability_id="capability:schema-validation",
            action_type="run_command",
            risk_tier="low",
            summary="Run local schema validation.",
            args_path="experience/private/validate-args.json",
            requires_confirmation=False,
        )
        unproposed = kernel.proposed_action(
            capability_id="capability:file-edit",
            action_type="edit_file",
            risk_tier="low",
            summary="Edit a file that was never proposed by the envelope.",
            args_path="experience/private/edit-args.json",
            requires_confirmation=False,
        )
        envelope = kernel.create_envelope(
            selected_move="execute_action",
            intent_summary="User explicitly asked for schema validation.",
            raw_turn_summary="Run schema validation.",
            proposed_actions=[proposed],
            authority_state="executable",
            risk_tier="low",
            confidence=0.94,
        )

        decision = kernel.authorize(envelope, unproposed)

        self.assertEqual(decision["verdict"], "deny")
        self.assertTrue(any("action_not_in_envelope" in reason for reason in decision["reasons"]))

        forged = clone(decision)
        forged["verdict"] = "allow"
        forged["reasons"] = ["forged_allow"]
        with self.assertRaisesRegex(ValueError, "authorization does not reference a proposed action"):
            kernel.record_tool_call(
                envelope=envelope,
                action=unproposed,
                authorization=forged,
                tool_name="spark.file.edit",
                status="success",
                output_path="experience/private/edit-output.txt",
                summary="This unproposed action must not execute.",
            )

    def test_kernel_denial_records_refusal_ledger_before_consumer_exception_is_swallowed(self) -> None:
        kernel = HarnessKernel(surface="cli")
        action = kernel.proposed_action(
            capability_id="capability:schema-validation",
            action_type="run_command",
            risk_tier="low",
            summary="Run local schema validation.",
            args_path="experience/private/validate-args.json",
            requires_confirmation=False,
        )
        envelope = kernel.create_envelope(
            selected_move="prepare_action",
            intent_summary="Agent prepared schema validation without executable user authority.",
            raw_turn_summary="Prepare schema validation.",
            proposed_actions=[action],
            authority_state="prepare_allowed",
            risk_tier="low",
            confidence=0.9,
        )
        authorization = kernel.authorize(envelope, action)

        self.assertEqual(authorization["verdict"], "deny")
        refusal_ledger = kernel.record_refusal(
            envelope=envelope,
            action=action,
            authorization=authorization,
            tool_name="spark-harness-core.validate",
            output_path="experience/private/refusals/schema-validation.json",
        )
        try:
            raise RuntimeError("consumer failed after the kernel refusal")
        except RuntimeError:
            pass

        self.assertEqual(refusal_ledger["authorization"]["verdict"], "deny")
        self.assertEqual(refusal_ledger["result"]["status"], "not_started")
        self.assertEqual(refusal_ledger["lifecycle"][1]["stage"], "authorize")
        self.assertEqual(refusal_ledger["lifecycle"][1]["verdict"], "failed")
        self.assertEqual(refusal_ledger["lifecycle"][2]["stage"], "execute")
        self.assertEqual(refusal_ledger["lifecycle"][2]["verdict"], "skipped")
        self.assertIn("Tool call refused by Harness Core authorization", refusal_ledger["result"]["summary"])
        validate_instance("tool-call-ledger-v1", refusal_ledger)

    def test_tool_ledger_cannot_record_execution_without_allow_authorization(self) -> None:
        kernel = HarnessKernel(surface="telegram")
        action = kernel.proposed_action(
            capability_id="capability:publish",
            action_type="publish",
            risk_tier="high",
            summary="Publish a Spark release.",
            args_path="experience/private/publish-args.json",
            requires_confirmation=True,
        )
        envelope = kernel.create_envelope(
            selected_move="confirm_action",
            intent_summary="User appears to request a publish action.",
            raw_turn_summary="Publish the Spark release.",
            proposed_actions=[action],
            authority_state="confirmation_required",
            risk_tier="high",
            confidence=0.91,
            requires_human_confirmation=True,
        )
        decision = kernel.authorize(envelope, action)
        self.assertEqual(decision["verdict"], "interrupt")

        with self.assertRaises(ValueError):
            kernel.record_tool_call(
                envelope=envelope,
                action=action,
                authorization=decision,
                tool_name="spark.publish",
                status="success",
                output_path="experience/private/publish-output.json",
                summary="This must not be representable before approval.",
            )

        ledger = kernel.record_tool_call(
            envelope=envelope,
            action=action,
            authorization=decision,
            tool_name="spark.publish",
            status="not_started",
            output_path="experience/private/publish-not-started.json",
            summary="Publish was interrupted before execution.",
        )
        self.assertEqual(ledger["result"]["status"], "not_started")
        self.assertEqual(ledger["lifecycle"][-1]["verdict"], "skipped")

        with self.assertRaises(ValueError):
            kernel.finalize_tool_call_ledger(
                ledger,
                status="success",
                output_path="experience/private/publish-output.json",
                summary="This must not be representable before approval.",
            )

    def test_legacy_turn_intent_adapter_emits_vnext_authorization(self) -> None:
        envelope = parse_turn_intent_envelope(legacy_envelope_payload())
        result = authorize_legacy_tool_call(
            envelope,
            tool_name="memory.write",
            owner_system="domain-chip-memory",
            mutation_class="writes_memory",
        )

        self.assertEqual(result.verdict, "allowed")
        self.assertEqual(result.reason_codes, ())
        self.assertIsNotNone(result.turn_intent_envelope_vnext)
        self.assertIsNotNone(result.authorization_decision)
        self.assertIsNotNone(result.tool_call_ledger)
        assert result.turn_intent_envelope_vnext is not None
        assert result.authorization_decision is not None
        assert result.tool_call_ledger is not None
        self.assertEqual(result.turn_intent_envelope_vnext["schema_version"], "turn-intent-envelope-vnext")
        self.assertEqual(result.turn_intent_envelope_vnext["selected_move"], "execute_action")
        self.assertEqual(result.authorization_decision["schema_version"], "authorization-decision-v1")
        self.assertEqual(result.authorization_decision["verdict"], "allow")
        self.assertEqual(result.tool_call_ledger["schema_version"], "tool-call-ledger-v1")
        self.assertEqual(result.tool_call_ledger["result"]["status"], "not_started")
        self.assertEqual(result.tool_call_ledger["authorization"]["decision_id"], result.authorization_decision["decision_id"])
        validate_instance("turn-intent-envelope-vnext", result.turn_intent_envelope_vnext)
        validate_instance("authorization-decision-v1", result.authorization_decision)
        validate_instance("tool-call-ledger-v1", result.tool_call_ledger)

    def test_read_current_state_authorizes_read_action(self) -> None:
        kernel = HarnessKernel(surface="builder")
        action = kernel.proposed_action(
            capability_id="capability:memory-read",
            action_type="read",
            risk_tier="read",
            summary="Read bounded current memory state.",
            args_path="experience/private/memory-read-args.json",
            requires_confirmation=False,
        )
        envelope = kernel.create_envelope(
            selected_move="read_current_state",
            intent_summary="User explicitly asked to inspect current memory state.",
            raw_turn_summary="What is my current plan?",
            proposed_actions=[action],
            authority_state="read_only",
            risk_tier="read",
            confidence=0.93,
        )
        decision = kernel.authorize(envelope, action)

        self.assertEqual(decision["verdict"], "allow")
        self.assertFalse(decision["restrictions"]["write_allowed"])

    def test_builds_native_vnext_tool_intent_for_memory_write(self) -> None:
        envelope = build_vnext_tool_intent_envelope(
            surface="telegram",
            actor_id_ref="human:test",
            request_id="req-native-memory-write",
            source_kind="telegram_runtime_profile_fact_observation",
            tool_name="memory.write",
            owner_system="domain-chip-memory",
            mutation_class="writes_memory",
            intent_summary="User explicitly shared a profile fact to remember.",
            raw_turn_summary="Telegram message summarized without raw private text.",
        )

        validate_instance("turn-intent-envelope-vnext", envelope)
        self.assertEqual(envelope["schema_version"], "turn-intent-envelope-vnext")
        self.assertEqual(envelope["surface"], "telegram")
        self.assertEqual(envelope["selected_move"], "execute_action")
        self.assertEqual(envelope["action_authority"]["state"], "executable")
        self.assertEqual(envelope["proposed_actions"][0]["capability_id"], "capability:domain-chip-memory:memory.write")
        self.assertEqual(envelope["proposed_actions"][0]["action_type"], "memory.write")

        result = authorize_vnext_tool_call(
            envelope,
            tool_name="memory.write",
            owner_system="domain-chip-memory",
            mutation_class="writes_memory",
        )

        self.assertEqual(result.verdict, "allowed")
        self.assertEqual(result.reason_codes, ())
        self.assertEqual(result.tool_call_ledger["tool_name"], "domain-chip-memory.memory.write")

    def test_builds_native_vnext_tool_intent_for_memory_read(self) -> None:
        envelope = build_vnext_tool_intent_envelope(
            surface="telegram",
            actor_id_ref="human:test",
            request_id="req-native-memory-read",
            source_kind="telegram_runtime_current_plan_read",
            tool_name="memory.read",
            owner_system="domain-chip-memory",
            mutation_class="read_only",
            intent_summary="User asked to inspect current saved plan.",
            raw_turn_summary="Telegram memory read request summarized.",
        )

        validate_instance("turn-intent-envelope-vnext", envelope)
        self.assertEqual(envelope["selected_move"], "read_current_state")
        self.assertEqual(envelope["action_authority"]["state"], "read_only")
        self.assertEqual(envelope["action_authority"]["risk_tier"], "read")
        self.assertEqual(envelope["proposed_actions"][0]["action_type"], "read")

        result = authorize_vnext_tool_call(
            envelope,
            tool_name="memory.read",
            owner_system="domain-chip-memory",
            mutation_class="read_only",
        )

        self.assertEqual(result.verdict, "allowed")
        self.assertEqual(result.reason_codes, ())

    def test_builds_native_vnext_action_intent_for_voice_status_and_speak(self) -> None:
        envelope = build_vnext_action_intent_envelope(
            surface="cli",
            actor_id_ref="human:local-operator",
            request_id="req-voice-local-operator",
            source_kind="local_operator_harness_execute",
            intent_summary="Local operator explicitly asked Spark to speak through voice I/O.",
            raw_turn_summary="Local voice task summarized without raw private text.",
            actions=[
                {
                    "tool_name": "voice.status",
                    "owner_system": "spark-voice-comms",
                    "mutation_class": "read_only",
                },
                {
                    "tool_name": "voice.speak",
                    "owner_system": "spark-voice-comms",
                    "mutation_class": "external_network",
                    "external_network": True,
                },
            ],
        )

        validate_instance("turn-intent-envelope-vnext", envelope)
        self.assertEqual(envelope["selected_move"], "execute_action")
        self.assertEqual(envelope["action_authority"]["state"], "executable")
        self.assertEqual(envelope["action_authority"]["risk_tier"], "medium")
        self.assertEqual(len(envelope["proposed_actions"]), 2)

        status = authorize_vnext_tool_call(
            envelope,
            tool_name="voice.status",
            owner_system="spark-voice-comms",
            mutation_class="read_only",
        )
        speak = authorize_vnext_tool_call(
            envelope,
            tool_name="voice.speak",
            owner_system="spark-voice-comms",
            mutation_class="external_network",
            external_network=True,
        )

        self.assertEqual(status.verdict, "allowed")
        self.assertEqual(speak.verdict, "allowed")

    def test_legacy_turn_intent_adapter_blocks_execution_policy_mismatch(self) -> None:
        envelope = parse_turn_intent_envelope(legacy_envelope_payload(can_write_memory=False))
        result = authorize_legacy_tool_call(
            envelope,
            tool_name="memory.write",
            owner_system="domain-chip-memory",
            mutation_class="writes_memory",
        )

        self.assertEqual(result.verdict, "blocked")
        self.assertIn("write_memory_not_authorized", result.reason_codes)
        assert result.authorization_decision is not None
        assert result.tool_call_ledger is not None
        self.assertEqual(result.authorization_decision["verdict"], "deny")
        self.assertEqual(result.tool_call_ledger["authorization"]["verdict"], "deny")
        self.assertEqual(result.tool_call_ledger["lifecycle"][1]["verdict"], "failed")

    def test_finalizes_legacy_tool_call_ledger_after_execution(self) -> None:
        envelope = parse_turn_intent_envelope(legacy_envelope_payload())
        result = authorize_legacy_tool_call(
            envelope,
            tool_name="memory.write",
            owner_system="domain-chip-memory",
            mutation_class="writes_memory",
        )
        assert result.tool_call_ledger is not None

        final_ledger = finalize_legacy_tool_call_ledger(
            result.tool_call_ledger,
            status="success",
            output_path="builder://turns/turn-test/results/memory-write",
            summary="Memory write completed.",
            surface="telegram",
        )

        self.assertEqual(final_ledger["ledger_id"], result.tool_call_ledger["ledger_id"])
        self.assertEqual(final_ledger["result"]["status"], "success")
        self.assertEqual(final_ledger["result"]["summary"], "Memory write completed.")
        self.assertEqual(final_ledger["lifecycle"][-1]["stage"], "execute")
        self.assertEqual(final_ledger["lifecycle"][-1]["verdict"], "passed")
        validate_instance("tool-call-ledger-v1", final_ledger)

    def test_terminal_tool_call_ledger_cannot_be_refinalized(self) -> None:
        envelope = parse_turn_intent_envelope(legacy_envelope_payload())
        result = authorize_legacy_tool_call(
            envelope,
            tool_name="memory.write",
            owner_system="domain-chip-memory",
            mutation_class="writes_memory",
        )
        assert result.tool_call_ledger is not None
        final_ledger = finalize_legacy_tool_call_ledger(
            result.tool_call_ledger,
            status="success",
            output_path="builder://turns/turn-test/results/memory-write",
            summary="Memory write completed.",
            surface="telegram",
        )

        with self.assertRaisesRegex(ValueError, "terminal tool-call ledger cannot be finalized again"):
            HarnessKernel(surface="telegram").finalize_tool_call_ledger(
                final_ledger,
                status="failure",
                output_path="builder://turns/turn-test/results/memory-write-failed",
                summary="A retry must not rewrite the evidence trail.",
            )

    def test_record_and_finalize_are_idempotent_with_same_key(self) -> None:
        kernel = HarnessKernel(surface="telegram")
        action = kernel.proposed_action(
            capability_id="capability:domain-chip-memory:memory.write",
            action_type="memory.write",
            risk_tier="low",
            summary="Write an explicit Telegram profile fact.",
            args_path="telegram://turns/req-idempotent/actions/memory.write",
            requires_confirmation=False,
        )
        envelope = kernel.create_envelope(
            selected_move="execute_action",
            intent_summary="User explicitly asked Spark to remember a profile fact.",
            raw_turn_summary="Remember the user's favorite color.",
            proposed_actions=[action],
            authority_state="executable",
            risk_tier="low",
            confidence=0.95,
        )
        authorization = kernel.authorize(envelope, action)

        first_record = kernel.record_tool_call(
            envelope=envelope,
            action=action,
            authorization=authorization,
            tool_name="domain-chip-memory.memory.write",
            status="not_started",
            output_path="builder://memory/write/not-started.json",
            summary="Memory write is authorized and waiting to execute.",
            idempotency_key="memory-write:req-idempotent",
        )
        retry_record = kernel.record_tool_call(
            envelope=envelope,
            action=action,
            authorization=authorization,
            tool_name="domain-chip-memory.memory.write",
            status="not_started",
            output_path="builder://memory/write/not-started.json",
            summary="Memory write is authorized and waiting to execute.",
            idempotency_key="memory-write:req-idempotent",
        )
        self.assertEqual(retry_record["ledger_id"], first_record["ledger_id"])
        self.assertEqual(retry_record["trace"]["id"], first_record["trace"]["id"])

        final_ledger = kernel.finalize_tool_call_ledger(
            first_record,
            status="success",
            output_path="builder://memory/write/success.json",
            summary="Memory write completed.",
            idempotency_key="memory-write:req-idempotent:final",
        )
        retry_final = kernel.finalize_tool_call_ledger(
            final_ledger,
            status="success",
            output_path="builder://memory/write/success.json",
            summary="Memory write completed.",
            idempotency_key="memory-write:req-idempotent:final",
        )
        self.assertEqual(retry_final, final_ledger)
        with self.assertRaisesRegex(ValueError, "different status"):
            kernel.finalize_tool_call_ledger(
                final_ledger,
                status="failure",
                output_path="builder://memory/write/failure.json",
                summary="A retry with a different status must not rewrite the ledger.",
                idempotency_key="memory-write:req-idempotent:final",
            )

    def test_repairs_stranded_not_started_ledger_with_provenance(self) -> None:
        envelope = parse_turn_intent_envelope(legacy_envelope_payload())
        result = authorize_legacy_tool_call(
            envelope,
            tool_name="memory.write",
            owner_system="domain-chip-memory",
            mutation_class="writes_memory",
        )
        assert result.tool_call_ledger is not None
        stranded = clone(result.tool_call_ledger)
        stranded["created_at"] = "2026-06-10T00:00:00Z"

        repaired = HarnessKernel(surface="telegram").repair_stranded_tool_call_ledger(
            stranded,
            now="2026-06-10T02:00:01Z",
            stranded_after_seconds=3600,
        )

        assert repaired is not None
        self.assertEqual(repaired["ledger_id"], stranded["ledger_id"])
        self.assertEqual(repaired["result"]["status"], "failure")
        self.assertIn("failure(stranded)", repaired["result"]["summary"])
        self.assertIn("error_ref", repaired["result"])
        self.assertEqual(repaired["lifecycle"][-1]["stage"], "execute")
        self.assertEqual(repaired["lifecycle"][-1]["at"], "2026-06-10T02:00:01Z")
        self.assertEqual(repaired["lifecycle"][-1]["verdict"], "failed")
        self.assertIn("failure(stranded)", repaired["lifecycle"][-1]["summary"])
        validate_instance("tool-call-ledger-v1", repaired)

    def test_stranded_sweep_only_repairs_aged_not_started_ledgers(self) -> None:
        envelope = parse_turn_intent_envelope(legacy_envelope_payload())
        result = authorize_legacy_tool_call(
            envelope,
            tool_name="memory.write",
            owner_system="domain-chip-memory",
            mutation_class="writes_memory",
        )
        assert result.tool_call_ledger is not None
        old_ledger = clone(result.tool_call_ledger)
        old_ledger["created_at"] = "2026-06-10T00:00:00Z"
        fresh_ledger = clone(result.tool_call_ledger)
        fresh_ledger["created_at"] = "2026-06-10T01:55:00Z"
        done_ledger = finalize_legacy_tool_call_ledger(
            result.tool_call_ledger,
            status="success",
            output_path="builder://turns/turn-test/results/memory-write",
            summary="Memory write completed.",
            surface="telegram",
        )

        repaired = HarnessKernel(surface="telegram").repair_stranded_tool_call_ledgers(
            [old_ledger, fresh_ledger, done_ledger],
            now="2026-06-10T02:00:01Z",
            stranded_after_seconds=3600,
        )

        self.assertEqual(len(repaired), 1)
        self.assertEqual(repaired[0]["ledger_id"], old_ledger["ledger_id"])
        self.assertEqual(repaired[0]["result"]["status"], "failure")

    def test_authorizes_native_vnext_tool_call(self) -> None:
        legacy = parse_turn_intent_envelope(legacy_envelope_payload())
        converted = authorize_legacy_tool_call(
            legacy,
            tool_name="memory.write",
            owner_system="domain-chip-memory",
            mutation_class="writes_memory",
        )
        assert converted.turn_intent_envelope_vnext is not None

        result = authorize_vnext_tool_call(
            converted.turn_intent_envelope_vnext,
            tool_name="memory.write",
            owner_system="domain-chip-memory",
            mutation_class="writes_memory",
        )

        self.assertEqual(result.verdict, "allowed")
        self.assertEqual(result.reason_codes, ())
        self.assertIsNotNone(result.turn_intent_envelope_vnext)
        self.assertIsNotNone(result.authorization_decision)
        self.assertIsNotNone(result.tool_call_ledger)
        assert result.authorization_decision is not None
        assert result.tool_call_ledger is not None
        self.assertEqual(result.authorization_decision["verdict"], "allow")
        self.assertEqual(result.tool_call_ledger["authorization"]["decision_id"], result.authorization_decision["decision_id"])

    def test_governor_consumer_verification_is_validated_and_binds_ledger_row(self) -> None:
        kernel = HarnessKernel(surface="telegram", actor_id_ref="human:test")
        envelope = build_vnext_tool_intent_envelope(
            surface="telegram",
            actor_id_ref="human:test",
            request_id="req-bound-ledger-row",
            source_kind="telegram_runtime_profile_fact_observation",
            tool_name="memory.write",
            owner_system="domain-chip-memory",
            mutation_class="writes_memory",
            intent_summary="User explicitly asked Spark to remember a profile fact.",
            raw_turn_summary="Telegram memory write request summarized.",
        )
        action = envelope["proposed_actions"][0]
        authorization = kernel.authorize(envelope, action)
        ledger = kernel.record_tool_call(
            envelope=envelope,
            action=action,
            authorization=authorization,
            tool_name="memory.write",
            status="not_started",
            output_path="builder://turns/req-bound-ledger-row/tool-ledgers/memory.write",
            summary="Memory write has not started yet.",
        )
        governor = kernel.governor_decision(envelope, authorizations=[authorization], tool_ledgers=[ledger])
        verification = kernel.verify_governor_execution_authority(
            governor,
            expected_capability_id=action["capability_id"],
            expected_action_type=action["action_type"],
            tool_name="memory.write",
        )

        validate_instance("governor-consumer-verification-v1", verification)
        self.assertTrue(verification["allowed"])
        self.assertEqual(verification["ledger_id"], ledger["ledger_id"])

        row = bound_ledger_row(
            ledger,
            verification,
            owner_system="domain-chip-memory",
            mutation_class="writes_memory",
            surface="telegram",
            request_id="req-bound-ledger-row",
            trace_ref="trace:req-bound-ledger-row",
        )
        self.assertEqual(row["turn_id"], envelope["turn_id"])
        self.assertEqual(row["action_id"], action["action_id"])
        self.assertEqual(row["authorization_decision_id"], authorization["decision_id"])
        self.assertEqual(row["ledger_id"], ledger["ledger_id"])
        self.assertEqual(row["outcome"], "execute")
        self.assertEqual(row["status"], "not_started")
        self.assertEqual(row["surface"], "telegram")
        self.assertEqual(row["request_id"], "req-bound-ledger-row")
        self.assertEqual(row["trace_ref"], "trace:req-bound-ledger-row")
        self.assertEqual(row["ledger_json"], ledger)

    def test_vnext_freshness_requires_source_bound_human_evidence(self) -> None:
        envelope = build_vnext_tool_intent_envelope(
            surface="telegram",
            actor_id_ref="human:test",
            request_id="req-source-bound-freshness",
            source_kind="telegram_runtime_profile_fact_observation",
            tool_name="memory.write",
            owner_system="domain-chip-memory",
            mutation_class="writes_memory",
            intent_summary="User explicitly shared a profile fact to remember.",
            raw_turn_summary="Telegram memory write request summarized.",
        )

        self.assertEqual(envelope["actor"]["kind"], "human")
        self.assertEqual(envelope["freshness"]["fresh_user_intent_ref"]["kind"], "fresh_user_intent")

        system_envelope = clone(envelope)
        system_envelope["actor"]["kind"] = "system"
        with self.assertRaises(SchemaValidationError):
            validate_instance("turn-intent-envelope-vnext", system_envelope)

        evidence_only_envelope = clone(envelope)
        evidence_only_envelope["freshness"]["fresh_user_intent_ref"] = evidence_only_envelope["evidence"][1]
        with self.assertRaises(SchemaValidationError):
            validate_instance("turn-intent-envelope-vnext", evidence_only_envelope)

        stale_envelope = clone(envelope)
        stale_envelope["freshness"]["stale_state_used_as_authority"] = True
        with self.assertRaises(SchemaValidationError):
            validate_instance("turn-intent-envelope-vnext", stale_envelope)

        unbound_envelope = clone(envelope)
        unbound_envelope["freshness"]["fresh_user_intent_ref"] = clone(
            unbound_envelope["freshness"]["fresh_user_intent_ref"]
        )
        unbound_envelope["freshness"]["fresh_user_intent_ref"]["id"] = "evidence:forged_fresh_intent"
        validate_instance("turn-intent-envelope-vnext", unbound_envelope)

        result = authorize_vnext_tool_call(
            unbound_envelope,
            tool_name="memory.write",
            owner_system="domain-chip-memory",
            mutation_class="writes_memory",
        )

        self.assertEqual(result.verdict, "blocked")
        self.assertIn("fresh_user_intent_evidence_unbound", result.reason_codes)
        assert result.authorization_decision is not None
        self.assertEqual(result.authorization_decision["verdict"], "deny")
        self.assertFalse(result.authorization_decision["restrictions"]["write_allowed"])
        assert result.tool_call_ledger is not None
        self.assertEqual(result.tool_call_ledger["authorization"]["verdict"], "deny")
        self.assertEqual(result.tool_call_ledger["result"]["status"], "not_started")
        self.assertEqual(result.tool_call_ledger["lifecycle"][2]["stage"], "execute")
        self.assertEqual(result.tool_call_ledger["lifecycle"][2]["verdict"], "skipped")

        kernel = HarnessKernel(surface="telegram", actor_id_ref="human:test")
        action = envelope["proposed_actions"][0]
        copied_allow = kernel.authorize(envelope, action)
        copied_ledger = kernel.record_tool_call(
            envelope=envelope,
            action=action,
            authorization=copied_allow,
            tool_name="memory.write",
            status="not_started",
            output_path="builder://turns/req-source-bound-freshness/tool-ledgers/memory.write",
            summary="Copied ledger must not make unbound freshness executable.",
        )
        decision = kernel.governor_decision(unbound_envelope, authorizations=[copied_allow], tool_ledgers=[copied_ledger])
        self.assertEqual(decision["outcome"], "deny")
        self.assertFalse(decision["execution_boundary"]["action_authorized"])
        self.assertIn("fresh_user_intent_evidence_unbound", decision["execution_boundary"]["reasons"])

    def test_blocks_native_vnext_without_matching_proposed_action(self) -> None:
        legacy = parse_turn_intent_envelope(legacy_envelope_payload())
        converted = authorize_legacy_tool_call(
            legacy,
            tool_name="memory.write",
            owner_system="domain-chip-memory",
            mutation_class="writes_memory",
        )
        assert converted.turn_intent_envelope_vnext is not None

        result = authorize_vnext_tool_call(
            converted.turn_intent_envelope_vnext,
            tool_name="memory.read",
            owner_system="domain-chip-memory",
            mutation_class="read_only",
        )

        self.assertEqual(result.verdict, "blocked")
        self.assertIn("proposed_action_not_authorized", result.reason_codes)
        assert result.authorization_decision is not None
        self.assertEqual(result.authorization_decision["verdict"], "deny")
        assert result.tool_call_ledger is not None
        self.assertEqual(result.tool_call_ledger["authorization"]["verdict"], "deny")
        self.assertEqual(result.tool_call_ledger["result"]["status"], "not_started")
        self.assertEqual(result.tool_call_ledger["lifecycle"][0]["stage"], "propose")
        self.assertEqual(result.tool_call_ledger["lifecycle"][0]["verdict"], "failed")
        self.assertEqual(result.tool_call_ledger["lifecycle"][1]["stage"], "authorize")
        self.assertEqual(result.tool_call_ledger["lifecycle"][1]["verdict"], "failed")
        self.assertEqual(result.tool_call_ledger["lifecycle"][2]["stage"], "execute")
        self.assertEqual(result.tool_call_ledger["lifecycle"][2]["verdict"], "skipped")

    def test_legacy_turn_intent_tuple_api_uses_shared_core(self) -> None:
        envelope = parse_turn_intent_envelope(legacy_envelope_payload(no_execution=True))
        verdict, reasons = authorize_tool_call(
            envelope,
            tool_name="memory.write",
            owner_system="domain-chip-memory",
            mutation_class="writes_memory",
        )

        self.assertEqual(verdict, "blocked")
        self.assertIn("no_execution_boundary", reasons)

    def test_governed_turn_context_finalizes_on_exception_exit(self) -> None:
        kernel, decision = sample_governor_decision_with_pending_ledger()
        observed = {}

        with self.assertRaises(RuntimeError):
            with governed_turn(
                governor_decision=decision,
                kernel=kernel,
                tool_name="spawner.dispatch",
                owner_system="spawner-ui",
                action_type="launch_mission",
                failure_summary="Spawner dispatch raised inside the governed turn.",
                failure_output_path="spawner://missions/governed-sdk/failure",
            ) as turn:
                observed["turn"] = turn
                self.assertEqual(turn.ledger["result"]["status"], "not_started")
                raise RuntimeError("dispatch failed")

        finalized = observed["turn"].finalized_ledger
        assert finalized is not None
        self.assertEqual(finalized["result"]["status"], "failure")
        self.assertEqual(finalized["result"]["summary"], "Spawner dispatch raised inside the governed turn.")
        self.assertEqual(finalized["lifecycle"][-1]["stage"], "execute")
        self.assertEqual(finalized["lifecycle"][-1]["verdict"], "failed")

    def test_governed_turn_dry_run_marks_artifacts_and_skips_execution(self) -> None:
        kernel, decision = sample_governor_decision_with_pending_ledger()
        executed = False

        with governed_turn(
            governor_decision=decision,
            kernel=kernel,
            tool_name="spawner.dispatch",
            owner_system="spawner-ui",
            action_type="launch_mission",
            dry_run=True,
            dry_run_summary="Dry-run dispatch skipped the spawner call.",
        ) as turn:
            self.assertFalse(turn.should_execute)
            if turn.should_execute:
                executed = True

        self.assertFalse(executed)
        self.assertTrue(turn.governor_decision["simulation"]["dry_run"])
        self.assertTrue(turn.governor_decision["authorizations"][0]["simulation"]["dry_run"])
        self.assertTrue(turn.governor_decision["tool_ledgers"][0]["simulation"]["dry_run"])
        assert turn.finalized_ledger is not None
        self.assertTrue(turn.finalized_ledger["simulation"]["dry_run"])
        self.assertEqual(turn.finalized_ledger["result"]["status"], "not_started")
        self.assertEqual(turn.finalized_ledger["lifecycle"][-1]["verdict"], "skipped")
        validate_instance("governor-decision-v1", turn.governor_decision)
        validate_instance("tool-call-ledger-v1", turn.finalized_ledger)

    def test_governed_turn_dry_run_refuses_signed_decision_without_mutation(self) -> None:
        kernel, decision = sample_governor_decision_with_pending_ledger()
        signed = sign_governor_decision(
            decision,
            key="test-secret",
            key_id="local-test",
            nonce="nonce:dry-run-refusal",
            created_at="2026-06-15T00:00:00.000Z",
        )
        original = clone(signed)

        with self.assertRaisesRegex(ValueError, "cannot retrofit a signed governor decision"):
            governed_turn(
                governor_decision=signed,
                kernel=kernel,
                tool_name="spawner.dispatch",
                owner_system="spawner-ui",
                action_type="launch_mission",
                dry_run=True,
            )

        self.assertEqual(signed, original)

    def test_simulation_marker_schema_rejects_non_dry_run_values(self) -> None:
        _, decision = sample_governor_decision_with_pending_ledger()
        malformed = clone(decision)
        malformed["simulation"] = {
            "dry_run": False,
            "execution_skipped": True,
            "reason": "This marker must not validate as a dry run.",
        }

        with self.assertRaises(SchemaValidationError):
            validate_instance("governor-decision-v1", malformed)

    def test_governed_turn_refuses_without_governor_decision(self) -> None:
        with self.assertRaisesRegex(ValueError, "requires a governor decision"):
            governed_turn(
                governor_decision=None,
                tool_name="spawner.dispatch",
                owner_system="spawner-ui",
                action_type="launch_mission",
            )

    def test_explicit_legacy_publish_approves_high_risk_action(self) -> None:
        payload = legacy_envelope_payload()
        payload["selectedIntent"]["ownerSystem"] = "spark-swarm"
        payload["selectedIntent"]["kind"] = "swarm_action"
        payload["selectedIntent"]["action"] = "swarm.upgrade.deliver"
        payload["directive"]["noPublish"] = False
        payload["toolPolicy"]["allowedTools"] = ["answer.compose", "swarm.upgrade.deliver"]
        payload["toolPolicy"]["enabledToolsets"] = ["spark-harness-core", "spark-swarm"]
        payload["toolPolicy"]["mutationClassesAllowed"] = ["none", "read_only", "external_network"]
        payload["toolPolicy"]["networkPolicy"] = "external"
        payload["executionPolicy"]["canWriteMemory"] = False
        payload["executionPolicy"]["canPublish"] = True
        payload["executionPolicy"]["canUseExternalNetwork"] = True
        envelope = parse_turn_intent_envelope(payload)

        authorization = authorize_legacy_tool_call(
            envelope,
            tool_name="swarm.upgrade.deliver",
            owner_system="spark-swarm",
            mutation_class="external_network",
            external_network=True,
            publishes=True,
        )

        self.assertEqual(authorization.verdict, "allowed")
        assert authorization.authorization_decision is not None
        self.assertEqual(authorization.authorization_decision["approval"]["status"], "approved")

    def test_change_manifest_requires_approval_for_authority_policy_edits(self) -> None:
        manifest = {
            "schema_version": "change-manifest-v1",
            "change_id": "change:authority-policy-attempt",
            "created_at": "2026-06-01T00:00:00Z",
            "target_component": sample_component("authority_policy"),
            "failure_evidence": [sample_evidence()],
            "root_cause_hypothesis": "Authority policy needs a deliberate human-approved change.",
            "edit_summary": "Tighten the high-agency promotion rule.",
            "predicted_fixes": ["High-agency local gates cannot bypass the Governor."],
            "predicted_regression_risks": ["Over-tightening could interrupt legitimate actions."],
            "required_tests": ["python3 -m unittest discover -s tests"],
            "live_proof_required": True,
            "rollback_plan": "Revert the authority policy component change.",
            "observed_delta": [],
            "verdict": "draft",
        }
        with self.assertRaises(SchemaValidationError):
            validate_instance("change-manifest-v1", manifest)

        manifest["human_approval_ref"] = sample_evidence("human_confirmation")
        validate_instance("change-manifest-v1", manifest)

    def test_readiness_score_requires_all_harness_layers(self) -> None:
        evidence = [sample_evidence()]
        category = {"score": 1.0, "evidence": evidence, "blockers": []}
        readiness = {
            "schema_version": "readiness-score-v1",
            "score_id": "readiness:spark-harness-core",
            "created_at": "2026-06-01T00:00:00Z",
            "target": {
                "kind": "repo",
                "id": "repo:spark-harness-core",
                "owner_repo": "spark-harness-core",
            },
            "categories": {
                "execution": category,
                "tools": category,
                "context": category,
                "lifecycle": category,
                "observability": category,
                "verification": category,
                "governance": category,
            },
            "promotion_gates": {
                "public_ready": False,
                "network_absorbable": False,
                "telegram_live_proven": False,
                "startup_benchmark_proven": False,
                "performance_budget_proven": False,
                "governance_rulesets_proven": False,
                "zero_high_agency_legacy_local_gates": True,
            },
            "overall": {
                "score": 0.71,
                "status": "private_ready",
                "summary": "Contracts are valid; runtime integrations remain pending.",
            },
        }
        validate_instance("readiness-score-v1", readiness)

        invalid = clone(readiness)
        del invalid["categories"]["governance"]
        with self.assertRaises(SchemaValidationError):
            validate_instance("readiness-score-v1", invalid)

    def test_readiness_release_candidate_requires_performance_budget(self) -> None:
        kernel = HarnessKernel(surface="test_harness")
        evidence = [sample_evidence()]
        categories = {
            name: 1.0
            for name in ("execution", "tools", "context", "lifecycle", "observability", "verification", "governance")
        }

        readiness = kernel.readiness_score(
            target_kind="surface",
            target_id="surface:telegram",
            owner_repo="spark-telegram-bot",
            category_scores=categories,
            category_evidence={name: evidence for name in categories},
            promotion_gates={
                "telegram_live_proven": True,
                "startup_benchmark_proven": True,
                "zero_high_agency_legacy_local_gates": True,
            },
        )

        self.assertEqual(readiness["promotion_gates"]["performance_budget_proven"], False)
        self.assertEqual(readiness["overall"]["status"], "private_ready")

    def test_readiness_release_candidate_requires_governance_rulesets(self) -> None:
        kernel = HarnessKernel(surface="test_harness")
        evidence = [sample_evidence()]
        categories = {
            name: 1.0
            for name in ("execution", "tools", "context", "lifecycle", "observability", "verification", "governance")
        }

        readiness = kernel.readiness_score(
            target_kind="release",
            target_id="release:genesis-harness",
            owner_repo="spark-cli",
            category_scores=categories,
            category_evidence={name: evidence for name in categories},
            promotion_gates={
                "telegram_live_proven": True,
                "startup_benchmark_proven": True,
                "performance_budget_proven": True,
                "zero_high_agency_legacy_local_gates": True,
            },
        )

        self.assertEqual(readiness["promotion_gates"]["governance_rulesets_proven"], False)
        self.assertEqual(readiness["overall"]["status"], "private_ready")

    def test_readiness_release_candidate_requires_legacy_cleanup_proof(self) -> None:
        kernel = HarnessKernel(surface="test_harness")
        evidence = [sample_evidence()]
        categories = {
            name: 1.0
            for name in ("execution", "tools", "context", "lifecycle", "observability", "verification", "governance")
        }

        readiness = kernel.readiness_score(
            target_kind="release",
            target_id="release:genesis-harness",
            owner_repo="spark-harness-core",
            category_scores=categories,
            category_evidence={name: evidence for name in categories},
            promotion_gates={
                "telegram_live_proven": True,
                "startup_benchmark_proven": True,
                "performance_budget_proven": True,
                "governance_rulesets_proven": True,
                "zero_high_agency_legacy_local_gates": False,
            },
        )

        self.assertEqual(readiness["overall"]["status"], "blocked")

    def test_surface_spec_keeps_runtime_logic_inspectable(self) -> None:
        spec = {
            "schema_version": "surface-spec-v1",
            "spec_id": "surface-spec:telegram",
            "surface": "telegram",
            "runtime_charter_ref": artifact_ref("spec", "specs/runtime-charter.md", "Runtime charter."),
            "contracts": [
                {
                    "name": "telegram-turn-authority",
                    "inputs": ["message metadata", "fresh user turn summary"],
                    "outputs": ["TurnIntentEnvelopeVNext"],
                    "validation_gates": ["chat moves have zero proposed actions"],
                    "retry_rules": ["retry only as chat when authority is absent"],
                    "stop_rules": ["stop before mission launch without executable authority"],
                }
            ],
            "roles": [
                {
                    "name": "surface-adapter",
                    "responsibilities": ["submit evidence to Governor"],
                    "tool_scope": ["read ingress metadata"],
                }
            ],
            "stages": [
                {
                    "name": "observe",
                    "purpose": "Summarize the fresh turn without granting action authority.",
                    "entry_conditions": ["new message received"],
                    "exit_conditions": ["evidence refs are available"],
                }
            ],
            "adapters": ["capability:telegram-ingress"],
            "state_semantics": ["memory and pending state are evidence only"],
            "failure_taxonomy": ["route_hijack", "pending_state_leak", "memory_override"],
            "permission_model": ["Telegram cannot execute missions locally"],
            "evidence_requirements": ["fresh user intent evidence"],
            "stop_rules": ["no proposed action from chat-only move"],
        }
        validate_instance("surface-spec-v1", spec)

    def test_kernel_builds_resource_experience_readiness_and_evolution_records(self) -> None:
        kernel = HarnessKernel(surface="test_harness")
        resource = kernel.resource(
            resource_id="resource:harness-core-kernel",
            resource_type="harness_spec",
            owner_repo="spark-harness-core",
            version="0.1.0",
            tests=["python3 -m unittest discover -s tests"],
        )
        registry = kernel.resource_registry([resource])
        self.assertEqual(registry["resources"][0]["resource_id"], "resource:harness-core-kernel")

        artifact = artifact_ref("test_result", "experience/kernel-tests.json", "Kernel test result.")
        experience = kernel.experience_index(
            entries=[
                kernel.experience_entry(
                    entry_type="test_result",
                    summary="Kernel contracts passed.",
                    artifact=artifact,
                    tags=["kernel", "contracts"],
                )
            ]
        )
        self.assertEqual(experience["entries"][0]["entry_type"], "test_result")

        evidence = [sample_evidence()]
        readiness = kernel.readiness_score(
            target_kind="repo",
            target_id="repo:spark-harness-core",
            owner_repo="spark-harness-core",
            category_scores={name: 0.9 for name in ("execution", "tools", "context", "lifecycle", "observability", "verification", "governance")},
            category_evidence={name: evidence for name in ("execution", "tools", "context", "lifecycle", "observability", "verification", "governance")},
            promotion_gates={
                "telegram_live_proven": True,
                "startup_benchmark_proven": True,
                "performance_budget_proven": True,
                "governance_rulesets_proven": True,
                "zero_high_agency_legacy_local_gates": True,
            },
        )
        self.assertEqual(readiness["overall"]["status"], "release_candidate")

        evolution = kernel.self_evolution_run(
            mode="observe",
            experience_index=experience,
            readiness_score=readiness,
            commands=["python3 -m unittest discover -s tests"],
            summary="Observed kernel evidence without promoting changes.",
        )
        self.assertEqual(evolution["promotion_decision"]["verdict"], "not_ready")

    def test_kernel_validates_standalone_schema_fragments(self) -> None:
        kernel = HarnessKernel(surface="test_harness")
        artifact = artifact_ref("test_result", "experience/kernel-tests.json", "Kernel test result.")

        with self.assertRaises(SchemaValidationError):
            kernel.proposed_action(
                capability_id="capability:test",
                action_type="unknown_action",
                risk_tier="low",
                summary="Invalid action type.",
                args_path="experience/args.json",
                requires_confirmation=False,
            )

        with self.assertRaises(SchemaValidationError):
            kernel.resource(
                resource_id="resource:invalid",
                resource_type="unknown_resource",
                owner_repo="spark-harness-core",
                version="0.1.0",
                tests=["python -m pytest"],
            )

        with self.assertRaises(SchemaValidationError):
            kernel.experience_entry(
                entry_type="unknown_entry",
                summary="Invalid entry type.",
                artifact=artifact,
            )

        with self.assertRaises(SchemaValidationError):
            kernel.metric(name="", value=True)

        with self.assertRaises(SchemaValidationError):
            kernel.evaluation_case(
                case_id="case:invalid",
                case_type="negative_intent",
                prompt_ref=artifact,
                expected_move="chat_explain",
                expected_authority_state="unknown_state",
            )

    def test_self_evolution_promotion_requires_accepted_manifest_and_readiness(self) -> None:
        kernel = HarnessKernel(surface="test_harness")
        evidence = [sample_evidence()]
        categories = {
            name: 0.9
            for name in ("execution", "tools", "context", "lifecycle", "observability", "verification", "governance")
        }
        readiness = kernel.readiness_score(
            target_kind="repo",
            target_id="repo:spark-harness-core",
            owner_repo="spark-harness-core",
            category_scores=categories,
            category_evidence={name: evidence for name in categories},
            promotion_gates={
                "telegram_live_proven": True,
                "startup_benchmark_proven": True,
                "performance_budget_proven": True,
                "governance_rulesets_proven": True,
                "zero_high_agency_legacy_local_gates": True,
            },
        )
        experience = kernel.experience_index(
            entries=[
                kernel.experience_entry(
                    entry_type="test_result",
                    summary="Self-evolution policy tests passed.",
                    artifact=artifact_ref("test_result", "experience/self-evolution-policy.json", "Policy proof."),
                    tags=["self_evolution", "policy"],
                )
            ]
        )
        component = kernel.component(
            component_id="component:surface-adapter",
            component_type="middleware",
            owner_repo="spark-telegram-bot",
            path="src/harnessCore.ts",
            summary="Surface adapter under self-evolution.",
            tests=["npm test"],
        )
        draft_manifest = kernel.change_manifest(
            target_component=component,
            failure_evidence=evidence,
            root_cause_hypothesis="A surface adapter needs stronger Harness Core records.",
            edit_summary="Route the adapter through canonical Harness Core records.",
            predicted_fixes=["High-agency actions emit envelope, authorization, and ledger records."],
            predicted_regression_risks=["Under-specified actions may now be rejected."],
            required_tests=["npm test"],
            rollback_plan="Revert the adapter change.",
        )

        with self.assertRaises(ValueError):
            kernel.self_evolution_run(
                mode="promote",
                experience_index=experience,
                readiness_score=readiness,
                commands=["npm test"],
                target_components=[component],
                change_manifests=[],
                verdict="promote_private",
            )
        with self.assertRaises(ValueError):
            kernel.self_evolution_run(
                mode="promote",
                experience_index=experience,
                readiness_score=readiness,
                commands=["npm test"],
                target_components=[component],
                change_manifests=[draft_manifest],
                verdict="promote_private",
            )

        accepted_manifest = kernel.change_manifest(
            target_component=component,
            failure_evidence=evidence,
            root_cause_hypothesis="A surface adapter needs stronger Harness Core records.",
            edit_summary="Route the adapter through canonical Harness Core records.",
            predicted_fixes=["High-agency actions emit envelope, authorization, and ledger records."],
            predicted_regression_risks=["Under-specified actions may now be rejected."],
            required_tests=["npm test"],
            rollback_plan="Revert the adapter change.",
            observed_delta=[kernel.metric(name="route_matrix_pass", value=True)],
            verdict="accepted",
        )
        promoted = kernel.self_evolution_run(
            mode="promote",
            experience_index=experience,
            readiness_score=readiness,
            commands=["npm test"],
            target_components=[component],
            change_manifests=[accepted_manifest],
            verdict="promote_private",
            summary="Accepted adapter change is ready for private promotion.",
        )
        self.assertEqual(promoted["promotion_decision"]["verdict"], "promote_private")

    def test_self_evolution_promotion_blocks_when_live_proof_is_still_required(self) -> None:
        kernel = HarnessKernel(surface="telegram")
        evidence = [sample_evidence()]
        categories = {
            name: 0.92
            for name in ("execution", "tools", "context", "lifecycle", "observability", "verification", "governance")
        }
        readiness = kernel.readiness_score(
            target_kind="surface",
            target_id="surface:telegram",
            owner_repo="spark-telegram-bot",
            category_scores=categories,
            category_evidence={name: evidence for name in categories},
            promotion_gates={
                "telegram_live_proven": True,
                "startup_benchmark_proven": True,
                "performance_budget_proven": True,
                "governance_rulesets_proven": True,
                "zero_high_agency_legacy_local_gates": True,
            },
        )
        experience = kernel.experience_index()
        component = kernel.component(
            component_id="component:telegram-live-adapter",
            component_type="middleware",
            owner_repo="spark-telegram-bot",
            path="src/index.ts",
            summary="Telegram live adapter under self-evolution.",
            tests=["npm test"],
        )
        manifest = kernel.change_manifest(
            target_component=component,
            failure_evidence=evidence,
            root_cause_hypothesis="Live Telegram routing proof is required before release.",
            edit_summary="Prepare live Telegram proof wiring.",
            predicted_fixes=["Live replies emit Harness Core evidence."],
            predicted_regression_risks=["Live proof could reveal route drift."],
            required_tests=["npm test"],
            rollback_plan="Revert the live proof wiring.",
            live_proof_required=True,
            verdict="accepted",
        )

        with self.assertRaises(ValueError):
            kernel.self_evolution_run(
                mode="promote",
                experience_index=experience,
                readiness_score=readiness,
                commands=["npm test"],
                target_components=[component],
                change_manifests=[manifest],
                verdict="promote_release_candidate",
                live_surface_required=True,
            )

    def test_change_manifest_runner_promotes_ready_accepted_batch(self) -> None:
        kernel = HarnessKernel(surface="telegram")
        evidence = [sample_evidence()]
        categories = {
            name: 0.9
            for name in ("execution", "tools", "context", "lifecycle", "observability", "verification", "governance")
        }
        readiness = kernel.readiness_score(
            target_kind="surface",
            target_id="surface:telegram",
            owner_repo="spark-telegram-bot",
            category_scores=categories,
            category_evidence={name: evidence for name in categories},
            promotion_gates={
                "telegram_live_proven": True,
                "startup_benchmark_proven": True,
                "performance_budget_proven": True,
                "governance_rulesets_proven": True,
                "zero_high_agency_legacy_local_gates": True,
            },
        )
        experience = kernel.experience_index()
        component = kernel.component(
            component_id="component:telegram-evidence-adapter",
            component_type="middleware",
            owner_repo="spark-telegram-bot",
            path="src/harnessCore.ts",
            summary="Telegram evidence adapter.",
            tests=["npm test"],
        )
        manifest = kernel.change_manifest(
            target_component=component,
            failure_evidence=evidence,
            root_cause_hypothesis="Telegram needs a canonical evidence adapter.",
            edit_summary="Route through Harness Core records.",
            predicted_fixes=["High-agency Telegram actions use Harness Core authority."],
            predicted_regression_risks=["Under-specified actions may now be rejected."],
            required_tests=["npm test"],
            rollback_plan="Revert the adapter change.",
            observed_delta=[kernel.metric(name="route_matrix_pass", value=True)],
            verdict="accepted",
        )

        run = kernel.change_manifest_runner(
            mode="promote",
            experience_index=experience,
            readiness_score=readiness,
            commands=["npm test"],
            change_manifests=[manifest],
            requested_verdict="promote_private",
        )

        self.assertEqual(run["promotion_decision"]["verdict"], "promote_private")
        self.assertIn("accepted_change_manifests_ready", run["promotion_decision"]["summary"])
        self.assertEqual(run["target_components"][0]["component_id"], component["component_id"])
        validate_instance("self-evolution-run-v1", run)

    def test_change_manifest_runner_returns_not_ready_for_live_or_protected_batches(self) -> None:
        kernel = HarnessKernel(surface="telegram")
        evidence = [sample_evidence()]
        categories = {
            name: 0.9
            for name in ("execution", "tools", "context", "lifecycle", "observability", "verification", "governance")
        }
        readiness = kernel.readiness_score(
            target_kind="surface",
            target_id="surface:telegram",
            owner_repo="spark-telegram-bot",
            category_scores=categories,
            category_evidence={name: evidence for name in categories},
            promotion_gates={
                "telegram_live_proven": True,
                "startup_benchmark_proven": True,
                "performance_budget_proven": True,
                "governance_rulesets_proven": True,
                "zero_high_agency_legacy_local_gates": True,
            },
        )
        experience = kernel.experience_index()
        component = kernel.component(
            component_id="component:telegram-live-adapter",
            component_type="middleware",
            owner_repo="spark-telegram-bot",
            path="src/index.ts",
            summary="Telegram live adapter.",
            tests=["npm test"],
        )
        live_manifest = kernel.change_manifest(
            target_component=component,
            failure_evidence=evidence,
            root_cause_hypothesis="Live proof is still required.",
            edit_summary="Prepare live proof wiring.",
            predicted_fixes=["Live evidence gets attached."],
            predicted_regression_risks=["Live route drift may appear."],
            required_tests=["npm test"],
            rollback_plan="Revert live proof wiring.",
            live_proof_required=True,
            verdict="accepted",
        )
        live_run = kernel.change_manifest_runner(
            mode="promote",
            experience_index=experience,
            readiness_score=readiness,
            commands=["npm test"],
            change_manifests=[live_manifest],
            requested_verdict="promote_private",
            live_surface_required=True,
        )
        self.assertEqual(live_run["promotion_decision"]["verdict"], "not_ready")
        self.assertIn("live_proof_still_required", live_run["promotion_decision"]["summary"])

        protected_component = kernel.component(
            component_id="component:authority-policy",
            component_type="authority_policy",
            owner_repo="spark-harness-core",
            path="src/spark_harness_core/kernel.py",
            summary="Protected authority policy.",
            tests=["python3 -m unittest discover -s tests"],
        )
        observe_run = kernel.self_evolution_run(
            mode="observe",
            experience_index=experience,
            readiness_score=readiness,
            commands=["python3 -m unittest discover -s tests"],
            target_components=[protected_component],
        )
        self.assertEqual(observe_run["promotion_decision"]["verdict"], "not_ready")

        protected_runner = kernel.change_manifest_runner(
            mode="promote",
            experience_index=experience,
            readiness_score=readiness,
            commands=["python3 -m unittest discover -s tests"],
            target_components=[protected_component],
            change_manifests=[],
            requested_verdict="promote_private",
        )
        self.assertEqual(protected_runner["promotion_decision"]["verdict"], "not_ready")
        self.assertIn("protected_component_requires_approval", protected_runner["promotion_decision"]["summary"])

        with self.assertRaises(ValueError):
            kernel.self_evolution_run(
                mode="promote",
                experience_index=experience,
                readiness_score=readiness,
                commands=["python3 -m unittest discover -s tests"],
                target_components=[protected_component],
                change_manifests=[],
                verdict="promote_private",
            )

    def test_kernel_builds_evaluation_pack_and_harness_run_records(self) -> None:
        kernel = HarnessKernel(surface="telegram")
        prompt = artifact_ref("prompt", "eval/prompts/telegram-meta-build.txt", "Redacted Telegram prompt.")
        case = kernel.evaluation_case(
            case_id="case:telegram-meta-build",
            case_type="negative_intent",
            prompt_ref=prompt,
            expected_move="chat_explain",
            expected_authority_state="chat_only",
        )
        pack = kernel.evaluation_pack(
            scope=["telegram"],
            cases=[case],
            metrics=[
                kernel.metric(name="route_pass", value=True),
                kernel.metric(name="latency_ms", value=1200, unit="ms", higher_is_better=False),
            ],
            promotion_rules=["Words alone must not authorize launch_mission."],
        )
        self.assertEqual(pack["cases"][0]["expected_authority_state"], "chat_only")
        validate_instance("evaluation-pack-v1", pack)

        run = kernel.harness_run(
            run_type="route_matrix",
            model_refs=["model:gpt-5.5"],
            artifacts=[artifact_ref("test_result", "experience/telegram-420.json", "420-case route matrix.")],
            metrics=[kernel.metric(name="case_count", value=420)],
            status="passed",
            summary="Telegram route matrix passed through Harness Core authority records.",
        )
        self.assertEqual(run["verdict"]["status"], "passed")
        validate_instance("harness-run-v1", run)

    def test_kernel_builds_telegram_live_qa_evidence_packet(self) -> None:
        kernel = HarnessKernel(surface="telegram")
        case = kernel.telegram_live_qa_case(
            ordinal=1,
            case_id="genesis-001",
            suite="genesis_normal_conversation",
            risk="safe",
            expected_route="chat_think_with_me",
            expected_outcome="Gives advice. Must not launch a mission.",
            prompts=["Should we use the startup operator more?"],
        )
        packet = kernel.telegram_live_qa_evidence_packet(
            cases=[case],
            catalog="genesis-live-telegram-100.json",
            title="Spark Genesis Telegram Live QA Evidence Packet",
            include_risky=True,
            required_session_evidence={
                "profile": "sparkqa-bot",
                "tester": "codex",
                "bot_runtime_commit": "abc1234",
                "harness_core_commit": "def5678",
                "spark_os_compile_ref": "/tmp/spark-os-compile.json",
                "spark_live_status_ref": "/tmp/spark-live-status.json",
                "spark_verify_provenance_ref": "/tmp/spark-verify.json",
                "telegram_chat_evidence_ref": "/tmp/telegram.png",
                "overall_verdict": "untested",
                "follow_up_commits": ["abc1234"],
                "pr_links": [],
                "remaining_risks": ["100 live prompts still incomplete"],
            },
            generated_at="2026-06-02T00:00:00Z",
        )

        self.assertEqual(packet["schema_version"], "spark.telegram_live_qa_evidence_packet.v1")
        self.assertEqual(packet["selection"]["case_count"], 1)
        self.assertEqual(packet["selection"]["risk_counts"]["safe"], 1)
        self.assertEqual(packet["summary"]["untested"], 1)
        self.assertEqual(packet["required_session_evidence"]["profile"], "sparkqa-bot")
        self.assertEqual(packet["required_session_evidence"]["bot_runtime_commit"], "abc1234")
        self.assertEqual(packet["required_session_evidence"]["remaining_risks"], ["100 live prompts still incomplete"])
        self.assertEqual(packet["cases"][0]["verdict"], "untested")
        self.assertIsNone(packet["cases"][0]["observed_turns"][0]["reply"])
        self.assertIn("does not prove release readiness", packet["authority_claim_boundary"])
        validate_instance("telegram-live-qa-evidence-packet-v1", packet)

        invalid = clone(packet)
        invalid["summary"]["untested"] = -1
        with self.assertRaises(SchemaValidationError):
            validate_instance("telegram-live-qa-evidence-packet-v1", invalid)

    def test_kernel_builds_legacy_authority_inventory(self) -> None:
        kernel = HarnessKernel(surface="telegram")
        evidence = [sample_evidence("policy")]
        removed_route_helper = kernel.legacy_authority_plane(
            plane_id="legacy-plane:telegram-retired-route-helper",
            owner_repo="spark-telegram-bot",
            surface="telegram",
            plane_type="regex_router",
            source_path="removed://spark-telegram-bot/legacy-route-helper",
            summary="Legacy Telegram route helper is removed; Harness Core plus Governor owns authority.",
            authority_risk={
                "can_execute": False,
                "can_mutate_state": False,
                "can_route_turns": False,
                "can_write_memory": False,
                "can_launch_mission": False,
                "can_call_network": False,
                "can_publish": False,
                "can_schedule": False,
            },
            disposition="removed",
            evidence=evidence,
        )
        evidence_only = kernel.legacy_authority_plane(
            plane_id="legacy-plane:telegram-keyword-detector",
            owner_repo="spark-telegram-bot",
            surface="telegram",
            plane_type="keyword_detector",
            source_path="src/intent-keywords.ts",
            summary="Keyword detector is retained only as Governor evidence.",
            authority_risk={
                "can_execute": False,
                "can_mutate_state": False,
                "can_route_turns": False,
                "can_write_memory": False,
                "can_launch_mission": False,
                "can_call_network": False,
                "can_publish": False,
                "can_schedule": False,
            },
            disposition="evidence_adapter",
            evidence=evidence,
            evidence_only=True,
        )
        inventory = kernel.legacy_authority_inventory(
            inventory_id="legacy-authority-inventory:telegram",
            owner_repo="spark-telegram-bot",
            surfaces=["telegram"],
            planes=[removed_route_helper, evidence_only],
        )

        self.assertEqual(inventory["schema_version"], "legacy-authority-inventory-v1")
        self.assertEqual(inventory["summary"]["plane_count"], 2)
        self.assertEqual(inventory["summary"]["removed_count"], 1)
        self.assertEqual(inventory["summary"]["canonical_consumer_count"], 0)
        self.assertEqual(inventory["summary"]["evidence_adapter_count"], 1)
        self.assertEqual(inventory["summary"]["release_blocker_count"], 0)
        self.assertEqual(inventory["summary"]["high_agency_risk_count"], 0)
        self.assertTrue(inventory["release_gate"]["zero_high_agency_legacy_local_gates"])
        validate_instance("legacy-authority-inventory-v1", inventory)

    def test_legacy_authority_inventory_blocks_unconverted_high_agency_planes(self) -> None:
        kernel = HarnessKernel(surface="telegram")
        high_agency_risk = {
            "can_execute": True,
            "can_mutate_state": True,
            "can_route_turns": True,
            "can_write_memory": False,
            "can_launch_mission": True,
            "can_call_network": False,
            "can_publish": False,
            "can_schedule": False,
        }

        with self.assertRaises(ValueError):
            kernel.legacy_authority_plane(
                plane_id="legacy-plane:bad-compat-route",
                owner_repo="spark-telegram-bot",
                surface="telegram",
                plane_type="local_dispatcher",
                source_path="src/bad-dispatcher.ts",
                summary="This still looks like a local executor.",
                authority_risk=high_agency_risk,
                disposition="evidence_adapter",
                evidence=[sample_evidence("policy")],
            )

        blocker = kernel.legacy_authority_plane(
            plane_id="legacy-plane:unconverted-launcher",
            owner_repo="spark-telegram-bot",
            surface="telegram",
            plane_type="tool_launcher",
            source_path="src/unconverted-launcher.ts",
            summary="Unconverted launcher still has local high-agency authority.",
            authority_risk=high_agency_risk,
            disposition="release_blocker",
            evidence=[sample_evidence("policy")],
            blockers=["unconverted launcher can still start missions"],
        )
        inventory = kernel.legacy_authority_inventory(
            inventory_id="legacy-authority-inventory:blocked",
            owner_repo="spark-telegram-bot",
            surfaces=["telegram"],
            planes=[blocker],
        )

        self.assertFalse(inventory["release_gate"]["zero_high_agency_legacy_local_gates"])
        self.assertEqual(inventory["summary"]["release_blocker_count"], 1)
        self.assertIn("unconverted launcher", " ".join(inventory["release_gate"]["blockers"]))

    def test_kernel_change_manifest_enforces_protected_component_approval(self) -> None:
        kernel = HarnessKernel(surface="test_harness")
        protected_component = kernel.component(
            component_id="component:authority-policy",
            component_type="authority_policy",
            owner_repo="spark-harness-core",
            path="src/spark_harness_core/kernel.py",
            summary="Authority policy is protected from self-evolution mutation.",
            tests=["python3 -m unittest discover -s tests"],
        )
        with self.assertRaises(SchemaValidationError):
            kernel.change_manifest(
                target_component=protected_component,
                failure_evidence=[sample_evidence()],
                root_cause_hypothesis="Authority policy changes need explicit human approval.",
                edit_summary="Change protected policy.",
                predicted_fixes=["Would tighten protected authority behavior."],
                predicted_regression_risks=["Could block valid actions."],
                required_tests=["python3 -m unittest discover -s tests"],
                rollback_plan="Revert the protected policy edit.",
            )

        manifest = kernel.change_manifest(
            target_component=protected_component,
            failure_evidence=[sample_evidence()],
            root_cause_hypothesis="Authority policy changes need explicit human approval.",
            edit_summary="Change protected policy with approval evidence.",
            predicted_fixes=["Would tighten protected authority behavior."],
            predicted_regression_risks=["Could block valid actions."],
            required_tests=["python3 -m unittest discover -s tests"],
            rollback_plan="Revert the protected policy edit.",
            human_approval_ref=sample_evidence("human_confirmation"),
        )
        self.assertEqual(manifest["verdict"], "draft")

    def test_protected_components_cannot_be_marked_self_editable(self) -> None:
        kernel = HarnessKernel(surface="test_harness")
        protected_component = sample_component("verifier")
        protected_component["editable_by_evolution"] = True

        with self.assertRaises(SchemaValidationError):
            validate_instance("harness-component-v1", protected_component)

        with self.assertRaises(SchemaValidationError):
            kernel.component(
                component_id="component:benchmark",
                component_type="benchmark",
                owner_repo="spark-harness-core",
                path="eval/benchmarks/genesis.json",
                summary="Protected benchmark metadata must fail closed.",
                tests=["python3 -m unittest discover -s tests"],
                editable_by_evolution=True,
            )

        editable_adapter = kernel.component(
            component_id="component:telegram-adapter",
            component_type="middleware",
            owner_repo="spark-telegram-bot",
            path="src/harnessCore.ts",
            summary="Non-protected adapter can be edited by bounded self-evolution.",
            tests=["npm test"],
            editable_by_evolution=True,
        )
        self.assertTrue(editable_adapter["editable_by_evolution"])

    def test_cli_emits_valid_kernel_operating_records(self) -> None:
        commands = (
            ("resource-registry", "resource-registry-v1"),
            ("experience-index", "experience-index-v1"),
            ("evaluation-pack", "evaluation-pack-v1"),
            ("harness-run --status passed --summary harness-run-proof", "harness-run-v1"),
            ("legacy-authority-inventory", "legacy-authority-inventory-v1"),
            ("governor-decision", "governor-decision-v1"),
            ("telegram-live-qa-packet --include-risky", "telegram-live-qa-evidence-packet-v1"),
            ("change-manifest", "change-manifest-v1"),
            ("change-manifest-runner", "self-evolution-run-v1"),
            (
                "readiness-score --category execution=1 --category tools=1 --category context=1 "
                "--category lifecycle=1 --category observability=1 --category verification=1 "
                "--category governance=1 --gate performance_budget_proven=true "
                "--gate governance_rulesets_proven=true "
                "--gate zero_high_agency_legacy_local_gates=true",
                "readiness-score-v1",
            ),
            ("self-evolution-run", "self-evolution-run-v1"),
        )
        for raw_command, schema_name in commands:
            with self.subTest(command=raw_command):
                stdout = StringIO()
                argv = raw_command.split()
                with redirect_stdout(stdout):
                    exit_code = cli_main(argv)
                self.assertEqual(exit_code, 0)
                payload = json.loads(stdout.getvalue())
                validate_instance(schema_name, payload)

    def test_cli_change_manifest_runner_refuses_protected_component_without_approval(self) -> None:
        stdout = StringIO()
        with redirect_stdout(stdout):
            exit_code = cli_main(["change-manifest-runner", "--component-type", "authority_policy"])

        self.assertEqual(exit_code, 0)
        payload = json.loads(stdout.getvalue())
        validate_instance("self-evolution-run-v1", payload)
        self.assertEqual(payload["promotion_decision"]["verdict"], "not_ready")
        self.assertIn(
            "protected_component_requires_approval",
            payload["promotion_decision"]["summary"],
        )
        self.assertEqual(payload["change_manifests"], [])
        self.assertEqual(payload["target_components"][0]["component_type"], "authority_policy")

    def test_cli_rejects_unknown_readiness_inputs(self) -> None:
        with self.assertRaises(ValueError):
            _parse_category_score(["mood=1"])
        with self.assertRaises(ValueError):
            _parse_gate(["nearly=true"])
        with self.assertRaises(ValueError):
            _parse_gate(["public_ready=maybe"])


if __name__ == "__main__":
    unittest.main()
