import json
import time
from unittest.mock import patch

from test_order_intake import capture, intake, rows


def _enable_agentic(settings, engine, *, auto_order=False):
    settings.inboxes["wa-1"]["agentic"] = {
        "enabled": True,
        "allowed_groups": ["g123"],
        "enabled_after": time.time() - 10000,
        "public_replies": False,
        "auto_order": auto_order,
    }
    engine.intake_management.config["wait_minutes"] = 2


def _capture_settled(store, identity="1", **changes):
    key = capture(store, identity, timestamp=time.time() - 200, **changes)
    with store.db() as db:
        db.execute("UPDATE jobs SET created=? WHERE id=?", (time.time() - 200, key))
    return key


def test_manual_order_proposal_keeps_review_with_accurate_reason(intake):
    settings, store, engine = intake
    _enable_agentic(settings, engine, auto_order=False)
    _capture_settled(store, "1", text="Đặt MET số lượng 5")
    call = {
        "role": "model",
        "parts": [
            {
                "functionCall": {
                    "name": "propose_order_draft",
                    "args": {"items": [{"ma_san_pham": "MET", "so_luong": 5}], "source_message_ids": ["1"]},
                }
            }
        ],
    }
    with (
        patch("hub.agent_loop.model_step", side_effect=[call, {"role": "model", "parts": [{"text": "Done"}]}]),
        patch("hub.agent_loop.verify_action"),
    ):
        assert engine.order_intake.poll()
    all_rows = rows(store)
    assert len(all_rows) == 1
    assert all_rows[0]["state"] == "review"
    result = json.loads(all_rows[0]["result"])
    assert result["reason"] == "Đã tạo đề xuất đơn ERP nội bộ; chờ kiểm tra/xử lý"
    assert not engine.erp.calls


def test_auto_order_dispatch_marks_parent_superseded(intake):
    settings, store, engine = intake
    _enable_agentic(settings, engine, auto_order=True)
    _capture_settled(store, "1", text="Đặt MET số lượng 5")
    call = {
        "role": "model",
        "parts": [
            {
                "functionCall": {
                    "name": "propose_order_draft",
                    "args": {"items": [{"ma_san_pham": "MET", "so_luong": 5}], "source_message_ids": ["1"]},
                }
            }
        ],
    }
    with (
        patch("hub.agent_loop.model_step", side_effect=[call, {"role": "model", "parts": [{"text": "Done"}]}]),
        patch("hub.agent_loop.verify_action"),
    ):
        assert engine.order_intake.poll()
    all_rows = rows(store)
    assert len(all_rows) == 2
    child = next(r for r in all_rows if json.loads(r["payload"]).get("proposal_parent"))
    parent = next(r for r in all_rows if not json.loads(r["payload"]).get("proposal_parent"))
    assert child["state"] == "awaiting_evidence"
    assert parent["state"] == "superseded"
    parent_res = json.loads(parent["result"])
    assert parent_res["reason"] == "Đã tách 1 đề xuất đơn ERP sang luồng xử lý độc lập"
    assert parent_res["independent_orders"][0]["run_id"] == child["id"]


def test_partial_failure_after_proposal_keeps_parent_in_review(intake):
    settings, store, engine = intake
    _enable_agentic(settings, engine, auto_order=True)
    _capture_settled(store, "1", text="Đặt MET số lượng 5")
    combined_call = {
        "role": "model",
        "parts": [
            {
                "functionCall": {
                    "name": "propose_order_draft",
                    "args": {"items": [{"ma_san_pham": "MET", "so_luong": 5}], "source_message_ids": ["1"]},
                }
            },
            {"functionCall": {"name": "delete_orders", "args": {}}},
        ],
    }
    with (
        patch("hub.agent_loop.model_step", return_value=combined_call),
        patch("hub.agent_loop.verify_action"),
    ):
        assert engine.order_intake.poll()
    all_rows = rows(store)
    parent = next(r for r in all_rows if not json.loads(r["payload"]).get("proposal_parent"))
    assert parent["state"] == "review"


def test_handoff_action_tool_reason_distinguishes_from_no_action(intake):
    settings, store, engine = intake
    _enable_agentic(settings, engine, auto_order=False)
    _capture_settled(store, "1", text="In mẫu mới 5 cái theo file thiết kế")
    call = {
        "role": "model",
        "parts": [
            {
                "functionCall": {
                    "name": "handoff_design_sample",
                    "args": {
                        "source_message_ids": ["1"],
                        "reason": "Chuyển luồng thiết kế",
                    },
                }
            }
        ],
    }
    with (
        patch("hub.agent_loop.model_step", side_effect=[call, {"role": "model", "parts": [{"text": "Done"}]}]),
    ):
        assert engine.order_intake.poll()
    run = rows(store)[0]
    assert run["state"] == "review"
    assert json.loads(run["result"])["reason"] == "Đã phân tích và chuyển luồng xử lý liên quan; chưa có đề xuất tạo đơn ERP"
