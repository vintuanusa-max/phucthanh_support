from decimal import Decimal
import json
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from hub.agent_loop import model_step, model_step_once
from hub.design_revision_notices import validate as validate_revision
from hub.order_intake import meter_quantities
from test_agent_order_dispatch_state import _capture_settled, _enable_agentic
from test_order_intake import intake, rows
from test_trial_images import IMAGE


def test_model_step_empty_stop_falls_back_to_structured_step():
    settings = SimpleNamespace(gemini_key="k", gemini_model="gemini-2.5-flash")
    expected = {"role": "model", "parts": [{"text": "Trao đổi thuần"}]}
    with (
        patch("hub.agent_loop.model_step_once", side_effect=[ValueError("GEMINI_EMPTY_CONTENT: STOP"), ValueError("GEMINI_EMPTY_CONTENT: STOP")]) as once,
        patch("hub.agent_loop.structured_step", return_value=expected) as fallback,
    ):
        result = model_step(settings, [{"role": "user", "parts": [{"text": "chào"}]}])
    assert result == expected
    assert once.call_count == 2
    assert fallback.call_count == 1


def test_model_step_once_rejects_thought_only_parts():
    settings = SimpleNamespace(gemini_key="k", gemini_model="gemini-2.5-flash", database=":memory:")
    fake_resp = SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: {
            "candidates": [
                {"finishReason": "STOP", "content": {"role": "model", "parts": [{"thought": True, "text": "thinking"}]}}
            ]
        },
    )
    with patch("hub.agent_loop.usage_post", return_value=fake_resp):
        with pytest.raises(ValueError, match="GEMINI_EMPTY_CONTENT: STOP"):
            model_step_once(settings, [{"role": "user", "parts": [{"text": "hi"}]}])


@pytest.mark.parametrize("reason", ["SAFETY", "BLOCK", "PROHIBITED_CONTENT"])
def test_model_step_safety_block_does_not_fallback(reason):
    settings = SimpleNamespace(gemini_key="k", gemini_model="gemini-2.5-flash")
    with (
        patch("hub.agent_loop.model_step_once", side_effect=ValueError(f"GEMINI_EMPTY_CONTENT: {reason}")),
        patch("hub.agent_loop.structured_step") as fallback,
    ):
        with pytest.raises(ValueError, match=reason):
            model_step(settings, [{"role": "user", "parts": [{"text": "hi"}]}])
    fallback.assert_not_called()


def test_agent_loop_repairs_source_batch_once_then_enforces(intake):
    settings, store, engine = intake
    _enable_agentic(settings, engine, auto_order=False)
    _capture_settled(store, "m_cur", text="chốt thêm 5050 mẫu này")
    bad_call = {
        "role": "model",
        "parts": [
            {
                "functionCall": {
                    "name": "propose_order_draft",
                    "args": {
                        "items": [{"ma_san_pham": None, "ten_mau": "Mẫu nón", "so_luong": 5050}],
                        "source_message_ids": ["m_cur", "m_old_quote"],
                    },
                }
            }
        ],
    }
    good_call = {
        "role": "model",
        "parts": [
            {
                "functionCall": {
                    "name": "propose_order_draft",
                    "args": {
                        "items": [{"ma_san_pham": None, "ten_mau": "Mẫu nón", "so_luong": 5050}],
                        "source_message_ids": ["m_cur"],
                        "reference_message_ids": ["m_old_quote"],
                    },
                }
            }
        ],
    }
    seen_responses = []

    def fake_step(s, contents):
        if len(contents) == 1:
            return bad_call
        seen_responses.append(contents[-1]["parts"][0]["functionResponse"]["response"])
        return good_call

    with patch("hub.agent_loop.model_step", side_effect=fake_step), patch("hub.agent_loop.verify_action") as verifier:
        assert engine.order_intake.poll()

    assert seen_responses[0]["state"] == "repair_draft_source_ids"
    assert seen_responses[0]["valid_batch_message_ids"] == ["m_cur"]
    assert verifier.call_count == 1
    with store.db() as db:
        assert db.execute("SELECT count(*) FROM agent_proposals").fetchone()[0] == 1
        assert db.execute("SELECT state FROM agent_runs").fetchone()[0] == "completed"


def test_agent_loop_blocks_repeated_source_batch_violation(intake):
    settings, store, engine = intake
    _enable_agentic(settings, engine, auto_order=False)
    _capture_settled(store, "m_cur", text="Đặt thêm 5050 cái mẫu này")
    bad_call_1 = {
        "role": "model",
        "parts": [{"functionCall": {"name": "propose_order_draft", "args": {"items": [{"ma_san_pham": None, "ten_mau": "A", "so_luong": 10}], "source_message_ids": ["m_cur", "m_old_1"]}}}],
    }
    bad_call_2 = {
        "role": "model",
        "parts": [{"functionCall": {"name": "propose_order_draft", "args": {"items": [{"ma_san_pham": None, "ten_mau": "A", "so_luong": 10}], "source_message_ids": ["m_cur", "m_old_2"]}}}],
    }
    with patch("hub.agent_loop.model_step", side_effect=[bad_call_1, bad_call_2]), patch("hub.agent_loop.verify_action") as verifier:
        assert engine.order_intake.poll()
    verifier.assert_not_called()
    assert rows(store)[0]["state"] == "review"
    assert "SOURCE_BATCH" in json.loads(rows(store)[0]["result"])["reason"]


def test_agent_loop_repairs_approval_source_once(intake):
    settings, store, engine = intake
    _enable_agentic(settings, engine, auto_order=False)
    settings.inboxes["wa-1"]["print_forward"] = {"enabled_after": time.time() - 1000, "thread_id": "123@g.us"}
    engine.order_intake.sync_policy("wa-1", {"zalo_internal_members": ["NV"], "whatsapp_internal_members": ["NV"]})
    _capture_settled(store, "staff_1", sender="NV", origin="staff", direction="outgoing", text="Chị xem cữ in nha", images=[IMAGE])
    _capture_settled(store, "cust_1", sender="Khách", origin="customer", direction="incoming", text="Nhìn hình thấy ok, làm nha")

    bad_call = {
        "role": "model",
        "parts": [{"functionCall": {"name": "handoff_print_approval", "args": {"source_message_ids": ["staff_1", "cust_1"], "reason": "Khách duyệt in"}}}],
    }
    good_call = {
        "role": "model",
        "parts": [{"functionCall": {"name": "handoff_print_approval", "args": {"source_message_ids": ["cust_1"], "reason": "Khách duyệt in"}}}],
    }
    seen_responses = []

    def fake_step(s, contents):
        if len(contents) == 1:
            return bad_call
        seen_responses.append(contents[-1]["parts"][0]["functionResponse"]["response"])
        return good_call

    with patch("hub.agent_loop.model_step", side_effect=fake_step):
        assert engine.order_intake.poll()

    assert seen_responses[0]["state"] == "repair_approval_source_ids"
    assert seen_responses[0]["valid_customer_message_ids"] == ["cust_1"]
    with store.db() as db:
        assert db.execute("SELECT state FROM agent_runs").fetchone()[0] == "completed"
        assert db.execute("SELECT message_id FROM agent_approval_handoffs").fetchall()[0][0] == "cust_1"


def test_design_revision_validate_normalizes_whitespace_and_joins_multi_messages():
    context = {
        "batch": [
            {"message_id": "img1", "role": "customer", "has_image": True, "text": ""},
            {"message_id": "req1", "role": "customer", "has_image": False, "text": "điều chỉnh  lại phần in xanh 6 cm dưới chân"},
            {"message_id": "req2", "role": "customer", "has_image": False, "text": "còn   phần trên là trắng như   thiết kế"},
        ]
    }
    req, imgs = validate_revision(
        {
            "request_message_ids": ["req1", "req2"],
            "image_message_ids": ["img1"],
            "customer_quote": "điều chỉnh lại phần in xanh 6 cm dưới chân còn phần trên là trắng như thiết kế",
            "change_spec": "Chỉnh phần in xanh 6cm dưới chân, phần trên giữ trắng",
        },
        context,
    )
    assert req == ["req1", "req2"]
    assert imgs == ["img1"]


def test_design_revision_validate_rejects_paraphrased_quote():
    context = {
        "batch": [
            {"message_id": "img1", "role": "customer", "has_image": True, "text": ""},
            {"message_id": "req1", "role": "customer", "has_image": False, "text": "điều chỉnh lại phần in xanh 6 cm dưới chân"},
        ]
    }
    with pytest.raises(ValueError, match="không khớp nguyên văn"):
        validate_revision(
            {
                "request_message_ids": ["req1"],
                "image_message_ids": ["img1"],
                "customer_quote": "sửa xanh 6cm dưới chân",
                "change_spec": "Chỉnh xanh 6cm",
            },
            context,
        )


def test_meter_quantities_extracts_attached_meters_and_excludes_dimensions():
    assert meter_quantities("[File Zalo: Grap bên anh gia vải in cho anh mỗi loại 8m Tuấn nhé = 16m .]") == {
        Decimal("8"),
        Decimal("16"),
    }
    assert meter_quantities("in 4,5m và 4.5 mét và 1.000m") == {
        Decimal("4.5"),
        Decimal("1000"),
    }
    assert meter_quantities("khổ 30cm dài 100mm diện tích 4m2 4m² 30x40m mẫu 10mẫu") == set()


def test_auto_order_dispatch_accepts_attached_meter_quantities(intake):
    settings, store, engine = intake
    _enable_agentic(settings, engine, auto_order=True)
    _capture_settled(
        store,
        "m_meter",
        text="[File Zalo: Grap bên anh gia vải in cho anh mỗi loại 8m Tuấn nhé = 16m .]",
    )
    call = {
        "role": "model",
        "parts": [
            {
                "functionCall": {
                    "name": "propose_order_draft",
                    "args": {
                        "items": [
                            {"ma_san_pham": None, "ten_mau": "", "so_luong": 8, "ghi_chu_mau_do": "mỗi loại 8m"},
                            {"ma_san_pham": None, "ten_mau": "", "so_luong": 8, "ghi_chu_mau_do": "mỗi loại 8m"},
                        ],
                        "fabric": "vải",
                        "source_message_ids": ["m_meter"],
                    },
                }
            }
        ],
    }
    with patch("hub.agent_loop.model_step", side_effect=[call]), patch("hub.agent_loop.verify_action"):
        assert engine.order_intake.poll()

    all_rows = rows(store)
    child = [r for r in all_rows if r["id"] != json.loads(r["payload"]).get("model_parent") and json.loads(r["payload"]).get("proposal_parent")]
    assert len(child) == 1
    assert child[0]["state"] == "awaiting_evidence", child[0]["result"]
    assert not engine.erp.calls


def test_auto_order_dispatch_still_rejects_unmatched_quantity_and_piece_mismatch(intake):
    settings, store, engine = intake
    _enable_agentic(settings, engine, auto_order=True)
    _capture_settled(store, "m_bad", text="in 10 cái, khổ 1.5m")
    call = {
        "role": "model",
        "parts": [
            {
                "functionCall": {
                    "name": "propose_order_draft",
                    "args": {
                        "items": [{"ma_san_pham": None, "ten_mau": "", "so_luong": 1.5, "ghi_chu_mau_do": ""}],
                        "source_message_ids": ["m_bad"],
                    },
                }
            }
        ],
    }
    with patch("hub.agent_loop.model_step", side_effect=[call]), patch("hub.agent_loop.verify_action"):
        assert engine.order_intake.poll()

    all_rows = rows(store)
    child = [r for r in all_rows if json.loads(r["payload"]).get("proposal_parent")]
    assert len(child) == 1
    assert child[0]["state"] == "review"
    assert "Số lượng không xuất hiện trong tin nguồn" in json.loads(child[0]["result"])["reason"]
    assert not engine.erp.calls
