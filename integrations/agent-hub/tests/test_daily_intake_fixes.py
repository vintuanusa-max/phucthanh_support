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


@pytest.mark.parametrize(
    "sample_text",
    [
        "in test trên vải poly mịn e đã gửi c nhé",
        "Cháu sắp xếp cái đai thử coi được in chưa? In cho cô coi rồi có gì làm luôn",
    ],
)
def test_vemau_allows_test_and_trial_requests(intake, sample_text):
    from hub.models import IntakeDecision

    settings, store, engine = intake
    _enable_agentic(settings, engine, auto_order=True)
    _capture_settled(store, "m_test", text=sample_text)
    run_id = "run-vemau-test"
    payload = {
        "messages": ["m_test"],
        "group_name": "Khách - A",
        "sender": "Khách",
        "sender_key": "k1",
        "unified_intake": True,
    }
    with store.db() as db:
        db.execute(
            "INSERT INTO intake_runs(id,account,thread_id,conversation,state,payload,result,created) VALUES(?,?,?,?,?,?,?,?)",
            (run_id, "wa-1", "g123", 20, "queued", json.dumps(payload), "{}", time.time()),
        )
        cap_payload = json.loads(db.execute("SELECT payload FROM captures WHERE message_id=?", ("m_test",)).fetchone()[0])
    run = dict(id=run_id, account="wa-1", thread_id="g123", conversation=20, payload=json.dumps(payload))
    msgs = [("m_test", cap_payload)]
    dec = IntakeDecision(
        action="draft_order",
        source_message_ids=[1],
        orders=[{"ma_san_pham": "VEMAU", "ten_mau": "Mẫu test", "so_luong": 2, "ghi_chu_mau_do": sample_text}],
    )
    with patch("hub.drive_order_brief.collect_drive_order", return_value=None):
        engine.order_intake.analyze(run, payload, msgs, agent_decision=dec)
    with store.db() as db:
        row = db.execute("SELECT state FROM intake_runs WHERE id=?", (run_id,)).fetchone()
    assert row["state"] == "awaiting_evidence"


def test_vemau_still_rejects_color_selection_without_sample_request(intake):
    from hub.models import IntakeDecision

    settings, store, engine = intake
    _enable_agentic(settings, engine, auto_order=True)
    _capture_settled(store, "m_color", text="chọn màu số 1 nhé em")
    run_id = "run-vemau-reject"
    payload = {
        "messages": ["m_color"],
        "group_name": "Khách - A",
        "sender": "Khách",
        "sender_key": "k1",
        "unified_intake": True,
    }
    with store.db() as db:
        db.execute(
            "INSERT INTO intake_runs(id,account,thread_id,conversation,state,payload,result,created) VALUES(?,?,?,?,?,?,?,?)",
            (run_id, "wa-1", "g123", 20, "queued", json.dumps(payload), "{}", time.time()),
        )
        cap_payload = json.loads(db.execute("SELECT payload FROM captures WHERE message_id=?", ("m_color",)).fetchone()[0])
    run = dict(id=run_id, account="wa-1", thread_id="g123", conversation=20, payload=json.dumps(payload))
    msgs = [("m_color", cap_payload)]
    dec = IntakeDecision(
        action="draft_order",
        source_message_ids=[1],
        orders=[{"ma_san_pham": "VEMAU", "ten_mau": "Màu 1", "so_luong": 2, "ghi_chu_mau_do": ""}],
    )
    with pytest.raises(ValueError, match="Product code is not present in source text"):
        engine.order_intake.analyze(run, payload, msgs, agent_decision=dec)


def test_quality_audit_handles_large_jpg_without_decompression_bomb(tmp_path):
    from PIL import Image
    from hub.quality_audit import audit_jpg_export

    rel_dir = tmp_path / "AN NGUYEN" / "DESIGNER" / "Yuki_Cafe_Cuoi" / "REVIEW-1"
    rel_dir.mkdir(parents=True)
    jpg_path = rel_dir / "Yuki_Cafe_Cuoi.jpg"
    Image.new("CMYK", (600, 960), (0, 200, 100, 0)).save(jpg_path, format="JPEG", dpi=(300, 300))
    plan = {
        "renderer": "original_pdf_v1",
        "order_code": "Yuki Cafe Cuoi",
        "panels": [{"name": "page_1", "output_cm": [600 * 2.54 / 300, 960 * 2.54 / 300], "corner_marks": False}],
    }
    report = {"panels": [{"name": "page_1", "size_cm": [600 * 2.54 / 300, 960 * 2.54 / 300], "file": "Yuki_Cafe_Cuoi.jpg"}]}
    # Simulate Pillow limit lower than image pixels (would raise DecompressionBombError without fix).
    with patch.object(Image, "MAX_IMAGE_PIXELS", 100_000):
        audit = audit_jpg_export(
            plan,
            report,
            archive_root=tmp_path,
            archive_relative="AN NGUYEN/DESIGNER/Yuki_Cafe_Cuoi/REVIEW-1",
            verification={"pass": True, "issues": []},
        )
        assert Image.MAX_IMAGE_PIXELS == 100_000
    assert audit["passed"] is True
    assert audit["panels"][0]["pixel_source"] == "archive_jpg"
    assert audit["panels"][0]["actual_size_cm"] == [5.08, 8.128]


def test_artwork_checks_discover_does_not_expose_routing_psd_to_pending(tmp_path, monkeypatch):
    import hashlib
    from test_hub import setup as hub_setup

    s, store, engine = hub_setup.__wrapped__(tmp_path)
    archive = tmp_path / "archive"
    psd_rel = "INJAE/2026-12/originals/abc__n270.psd"
    psd_path = archive / psd_rel
    psd_path.parent.mkdir(parents=True)
    psd_bytes = b"8BPS-fake-psd"
    psd_path.write_bytes(psd_bytes)
    sha = hashlib.sha256(psd_bytes).hexdigest()

    monkeypatch.setenv("HUB_SOURCE_ARCHIVE", str(archive))
    s.inboxes["wa-1"].update(channel="zalo", capture_enabled=True, archive_root=str(archive))
    store.bind("wa-1", "g3427098896227768665", "INJAE", 10, 20)
    engine.order_intake.sync_policy("wa-1", {"zalo_internal_members": []})
    brief_payload = {
        "account": "wa-1",
        "thread_id": "g3427098896227768665",
        "conversation_id": 20,
        "created_at": time.time() + 10,
        "sources": [
            {
                "message_id": "m1",
                "text": "in test",
                "assets": [
                    {
                        "id": "a1",
                        "name": "n270.psd",
                        "kind": "file",
                        "state": "ready",
                        "relative_path": psd_rel,
                        "sha256": sha,
                        "size": len(psd_bytes),
                    }
                ],
            }
        ],
        "brief": {"title": "n270.psd"},
    }
    with store.db() as db:
        db.execute(
            "INSERT INTO design_briefs(id,run_id,account,thread_id,conversation,payload,created) VALUES(?,?,?,?,?,?,?)",
            ("b1", "r1", "wa-1", "g3427098896227768665", 20, json.dumps(brief_payload), time.time()),
        )

    seen_pending_during_route = []

    def spy_shared_source(*args, **kwargs):
        seen_pending_during_route.append(engine.artwork_checks.pending("wa-1"))
        return psd_path

    with patch("hub.shared_source.shared_source", side_effect=spy_shared_source):
        engine.artwork_checks.discover("wa-1")

    assert seen_pending_during_route == [None]
    assert engine.artwork_checks.pending("wa-1") is None
    with store.db() as db:
        row = db.execute("SELECT state, result FROM artwork_checks WHERE brief_id='b1'").fetchone()
    assert row["state"] == "done"
    assert json.loads(row["result"])["state"] == "routed_jpg"


def test_original_pdf_export_skips_image_streams_during_icc_scan(tmp_path):
    try:
        import pymupdf as fitz
    except ImportError:
        pytest.skip("pymupdf not installed")
    from test_output_names_and_daily_fixes import _load_worker_module

    mod = _load_worker_module("original_pdf_export_bomb_test", "original_pdf_export.py")
    if mod is None:
        pytest.skip("original_pdf_export.py not found")

    pdf_path = tmp_path / "cmyk_with_image.pdf"
    doc = fitz.open()
    page = doc.new_page(width=200, height=100)
    page.draw_rect(fitz.Rect(10, 10, 190, 90), fill=(0.2, 0.4, 0.6))
    from PIL import Image

    img_path = tmp_path / "img.jpg"
    Image.new("CMYK", (100, 100), (0, 200, 100, 0)).save(img_path, format="JPEG")
    page.insert_image(fitz.Rect(20, 20, 80, 80), filename=str(img_path))
    doc.save(pdf_path)
    doc.close()

    real_open = fitz.open

    def guarded_open(*args, **kwargs):
        d = real_open(*args, **kwargs)
        orig_xref_stream = d.xref_stream

        def fail_on_image_stream(xref):
            if d.xref_get_key(xref, "Subtype")[1] == "/Image":
                raise fitz.FzErrorFormat("code=7: compression bomb detected")
            return orig_xref_stream(xref)

        d.xref_stream = fail_on_image_stream
        return d

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    job = {
        "archive_relative": "AN NGUYEN/DESIGNER/test/REVIEW-1",
        "plan": {
            "order_code": "test_cmyk",
            "source_kind": "pdf",
            "panels": [{"name": "page_1", "output_cm": [200 * 2.54 / 72, 100 * 2.54 / 72]}],
        },
    }
    with patch.object(fitz, "open", side_effect=guarded_open):
        res = mod.export(job, pdf_path, out_dir)
    assert res["report"]["original_pdf_verified"] is True
    assert res["report"]["panels"][0]["mode"] == "CMYK"


def _load_live_zalo_modules(*subnames):
    import importlib
    import sys
    from pathlib import Path

    zcode = Path(r"C:\Users\Admin\AppData\Local\PhucThanh\ZaloDesktopReader\code")
    if not zcode.is_dir():
        zcode = Path(__file__).resolve().parents[4] / "phucthanh_support" / "integrations" / "agent-hub"
    saved = {k: sys.modules.pop(k) for k in list(sys.modules) if k == "zalo_desktop" or k.startswith("zalo_desktop.")}
    sys.path.insert(0, str(zcode))
    try:
        return [importlib.import_module("zalo_desktop." + sub) for sub in subnames]
    finally:
        sys.path.remove(str(zcode))
        for k in list(sys.modules):
            if k == "zalo_desktop" or k.startswith("zalo_desktop."):
                sys.modules.pop(k, None)
        sys.modules.update(saved)


def test_zalo_order_sync_preserves_scope_on_error_and_reader_waits_for_scope(tmp_path):
    codec_mod, order_sync_mod, reader_mod, slip_sync_mod = _load_live_zalo_modules("codec", "order_sync", "reader", "slip_sync")
    SnapshotError = codec_mod.SnapshotError
    synchronize = order_sync_mod.synchronize
    zalo_capture = reader_mod.capture

    policy_file = tmp_path / "policy.json"
    policy_file.write_text(json.dumps({"zalo_internal_members": ["NV"], "zalo_contact_rules": []}), encoding="utf-8")
    home = tmp_path / "state"
    home.mkdir()

    class FakeResp:
        def __init__(self, data):
            self._data = data

        def raise_for_status(self):
            return None

        def json(self):
            return self._data

    class FakeHttp:
        def __init__(self):
            self.fail = False

        def post(self, path, json=None):
            if self.fail:
                raise RuntimeError("hub down")
            return FakeResp({"scope": {"enabled_after": 100}})

        def get(self, path):
            return FakeResp({"job": None})

    reader = SimpleNamespace(
        home=home,
        cfg={"account": "zalo-personal-1", "order_policy_file": str(policy_file)},
        http=FakeHttp(),
    )
    with patch.object(slip_sync_mod, "synchronize"):
        # Ensure order_sync uses our loaded slip_sync_mod cleanly.
        import sys
        with patch.dict(sys.modules, {"zalo_desktop.slip_sync": slip_sync_mod}):
            synchronize(reader)
    assert reader.cfg["order_intake"] == {"enabled_after": 100}
    assert (home / "order-scope.json").is_file()

    # Transient Hub failure must NOT erase order_policy or order_intake.
    reader.last_order_sync = 0
    reader.http.fail = True
    with pytest.raises(RuntimeError, match="hub down"):
        synchronize(reader)
    assert reader.cfg["order_intake"] == {"enabled_after": 100}
    assert "order_policy" in reader.cfg

    # Fresh reader with missing order_intake restores from order-scope.json before POST.
    fresh = SimpleNamespace(
        home=home,
        cfg={"account": "zalo-personal-1", "order_policy_file": str(policy_file)},
        http=FakeHttp(),
    )
    fresh.http.fail = True
    with pytest.raises(RuntimeError):
        synchronize(fresh)
    assert fresh.cfg["order_intake"] == {"enabled_after": 100}

    # capture() refuses to emit unsupported:2 when order_intake is not yet loaded.
    row = {"msgId": "1", "cliMsgId": "1", "fromUid": "u1", "dName": "Khách", "msgType": 2, "ev": 0, "serverTime": 200000, "sendDttm": 200000, "message": "x", "quote": None}
    fake_db = SimpleNamespace(execute=lambda *a, **k: SimpleNamespace(fetchone=lambda: None))
    with pytest.raises(SnapshotError, match="waiting_for_order_scope"):
        zalo_capture(row, "g123", {"account": "zalo-personal-1", "user_id": "bot", "order_policy_file": str(policy_file)}, b"0" * 32, fake_db)


def test_agent_loop_repairs_verifier_missing_item_once_and_blocks_second_fail(intake):
    settings, store, engine = intake
    _enable_agentic(settings, engine, auto_order=False)
    _capture_settled(store, "m_aha", text="In thêm cho em 18 m lưới \n10 vải giống toa này nua nhé")
    bad_call = {
        "role": "model",
        "parts": [{"functionCall": {"name": "propose_order_draft", "args": {"items": [{"ma_san_pham": None, "ten_mau": "Lưới", "so_luong": 18, "ghi_chu_mau_do": "18 mét lưới"}], "source_message_ids": ["m_aha"]}}}],
    }
    good_call = {
        "role": "model",
        "parts": [{"functionCall": {"name": "propose_order_draft", "args": {"items": [{"ma_san_pham": None, "ten_mau": "Lưới", "so_luong": 18, "ghi_chu_mau_do": "18 m lưới"}, {"ma_san_pham": None, "ten_mau": "Vải", "so_luong": 10, "ghi_chu_mau_do": "10 vải"}], "source_message_ids": ["m_aha"]}}}],
    }

    err = ValueError("VERIFY_REJECTED: thiếu 10 vải; missing_item [items]: thêm dòng 10 vải")
    err.verification = {"approved": False, "reason": "thiếu 10 vải", "issues": [{"code": "missing_item", "field": "items", "repair": "thêm 10 vải"}]}

    seen_responses = []

    def fake_step(s, contents):
        if len(contents) == 1:
            return bad_call
        seen_responses.append(contents[-1]["parts"][0]["functionResponse"]["response"])
        return good_call

    with patch("hub.agent_loop.model_step", side_effect=fake_step), patch("hub.agent_loop.verify_action", side_effect=[err, {"approved": True, "issues": []}]):
        assert engine.order_intake.poll()

    assert seen_responses[0]["state"] == "repair_proposal_from_verifier"
    with store.db() as db:
        assert db.execute("SELECT state FROM agent_runs").fetchone()[0] == "completed"
        assert db.execute("SELECT count(*) FROM agent_proposals").fetchone()[0] == 1


def test_agent_loop_verifier_repair_blocks_if_second_attempt_fails(intake):
    settings, store, engine = intake
    _enable_agentic(settings, engine, auto_order=False)
    _capture_settled(store, "m_aha2", text="In thêm cho em 18 m lưới \n10 vải giống toa này nua nhé")
    bad_call_1 = {
        "role": "model",
        "parts": [{"functionCall": {"name": "propose_order_draft", "args": {"items": [{"ma_san_pham": None, "ten_mau": "Lưới", "so_luong": 18}], "source_message_ids": ["m_aha2"]}}}],
    }
    bad_call_2 = {
        "role": "model",
        "parts": [{"functionCall": {"name": "propose_order_draft", "args": {"items": [{"ma_san_pham": None, "ten_mau": "Lưới", "so_luong": 18, "ghi_chu_mau_do": "still missing"}], "source_message_ids": ["m_aha2"]}}}],
    }
    err = ValueError("VERIFY_REJECTED: thiếu 10 vải; missing_item [items]: thêm dòng 10 vải")
    err.verification = {"approved": False, "reason": "thiếu 10 vải", "issues": [{"code": "missing_item", "field": "items", "repair": "thêm 10 vải"}]}

    with patch("hub.agent_loop.model_step", side_effect=[bad_call_1, bad_call_2]), patch("hub.agent_loop.verify_action", side_effect=[err, err]):
        assert engine.order_intake.poll()

    assert rows(store)[0]["state"] == "review"
    with store.db() as db:
        assert db.execute("SELECT state FROM agent_runs").fetchone()[0] == "review"


def test_document_preview_and_order_screenshot_tolerate_failed_pdf(tmp_path):
    from hub.document_preview import enrich
    prepare = _load_live_zalo_modules("order_screenshot")[0].prepare

    msgs = [
        {
            "account": "zalo-personal-1",
            "thread_id": "g5402324928935037742",
            "message_id": "m_failed_pdf",
            "origin": "customer",
            "sender": "Khách",
            "text": "[File Zalo: Yuzu Bar dau.pdf]",
            "timestamp": time.time() - 60,
            "assets": [{"id": "a1", "kind": "file", "name": "Yuzu Bar dau.pdf", "state": "failed", "relative_path": ""}],
        },
        {
            "account": "zalo-personal-1",
            "thread_id": "g5402324928935037742",
            "message_id": "m_qty",
            "origin": "customer",
            "sender": "Khách",
            "text": "in giúp e 1 tấm ạ",
            "timestamp": time.time() - 50,
            "assets": [],
        },
    ]
    enriched = enrich(msgs, tmp_path)
    assert "File chưa tải sẵn trên NAS" in enriched[0]["evidence_capture_note"]

    prepared, used = prepare(
        msgs,
        "job1",
        tmp_path,
        tmp_path / "cache",
        capture_fn=lambda *a: (_ for _ in ()).throw(ValueError("No Zalo window")),
        enrich_fn=lambda m, r: (_ for _ in ()).throw(ValueError("Preview error")),
    )
    assert used is True
    assert "Preview error" in prepared[1]["evidence_capture_note"]


def test_optional_fabric_verdict_and_an_nguyen_per_file_order(intake):
    from hub.prompt_contract import optional_fabric_verdict
    from hub.text_quantity_orders import explicit_quantity

    verdict = {
        "approved": False,
        "reason": "Thông tin chất liệu 'vải' được đề cập trong tên file nhưng chưa được ghi nhận vào trường ghi_chu_mau_do của sản phẩm.",
        "issues": [{"code": "missing_information", "field": "items[0].ghi_chu_mau_do", "repair": "Thêm thông tin chất liệu 'vải' vào ghi_chu_mau_do"}],
    }
    res = optional_fabric_verdict(verdict, {"items": [{"ma_san_pham": None, "so_luong": 1}]}, {"thread_id": "g5402324928935037742"})
    assert res["approved"] is True

    # Non-fabric missing_item must still stay rejected.
    item_verdict = {
        "approved": False,
        "reason": "Thiếu dòng sản phẩm",
        "issues": [{"code": "missing_item", "field": "items", "repair": "Thêm dòng 10 vải"}],
    }
    assert optional_fabric_verdict(item_verdict, {"items": [{"ma_san_pham": None, "so_luong": 18}]}, {"thread_id": "g123"})["approved"] is False

    assert explicit_quantity({"origin": "customer", "text": "@In Phúc Thanh in giúp e mỗi file 1 tấm nha"}) == {
        "quantity": "1",
        "unit": "tấm",
        "per_file": True,
    }

    settings, store, engine = intake
    _enable_agentic(settings, engine, auto_order=True)
    store.bind("wa-1", "g5402324928935037742", "AN NGUYÊN-Xưởng In Vải-IN PHÚC THANH", 27, 27)
    engine.order_intake.resolve_customer_binding = lambda r, g: {"customer_id": "CUST_AN", "customer_name": "AN NGUYEN"}
    engine.erp.match_order = lambda cid, mid: {"truncated": False, "matches": []}
    for idx in range(1, 7):
        _capture_settled(
            store,
            f"f_{idx}",
            thread_id="g5402324928935037742",
            display_name="AN NGUYÊN-Xưởng In Vải-IN PHÚC THANH",
            text=f"[File Zalo: Mau_{idx}.pdf]",
            assets=[{"id": f"{idx:064x}", "name": f"Mau_{idx}.pdf", "kind": "file", "state": "ready", "relative_path": f"AN NGUYEN/2026-12/originals/Mau_{idx}.pdf", "sha256": "a" * 64}],
        )
    _capture_settled(
        store,
        "f_qty",
        thread_id="g5402324928935037742",
        display_name="AN NGUYÊN-Xưởng In Vải-IN PHÚC THANH",
        text="@In Phúc Thanh in giúp e mỗi file 1 tấm nha",
    )
    assert engine.order_intake.poll()
    r = rows(store)[0]
    assert r["state"] == "awaiting_evidence"
    orders = json.loads(r["payload"])["orders"]
    assert len(orders) == 6
    assert all(o["ma_san_pham"] == "MET" and o["so_luong"] == "1" for o in orders)


def test_uncovered_quantities_ignores_zalo_file_wrapper_tokens(intake):
    from hub.text_quantity_orders import uncovered_quantities

    filenames = [
        "Daigu In Garden - vai 1m2 vs 1m8.pdf",
        "Daigu in Garden - Vai 1m vs 1m7.pdf",
        "Daigu in Garden dau - vai 1m vs 1m6.pdf",
        "Yuki Cafe Cuoi.pdf",
        "Yuki cafe đầu.pdf",
        "Yuki Cafe giữa.pdf",
    ]
    msgs = [
        {"message_id": f"m_{idx}", "origin": "customer", "text": f"[File Zalo: {name}]"}
        for idx, name in enumerate(filenames, 1)
    ] + [{"message_id": "m_qty", "origin": "customer", "text": "@In Phúc Thanh in giúp e mỗi file 1 tấm nha"}]
    assert uncovered_quantities(msgs) == []

    settings, store, engine = intake
    _enable_agentic(settings, engine, auto_order=True)
    store.bind("wa-1", "g5402324928935037742", "AN NGUYÊN-Xưởng In Vải-IN PHÚC THANH", 27, 27)
    engine.order_intake.resolve_customer_binding = lambda r, g: {"customer_id": "CUST_AN", "customer_name": "AN NGUYEN"}
    engine.erp.match_order = lambda cid, mid: {"truncated": False, "matches": []}
    for idx, name in enumerate(filenames, 1):
        _capture_settled(
            store,
            f"dg_{idx}",
            thread_id="g5402324928935037742",
            display_name="AN NGUYÊN-Xưởng In Vải-IN PHÚC THANH",
            text=f"[File Zalo: {name}]",
            assets=[{"id": f"{idx + 10:064x}", "name": name, "kind": "file", "state": "ready", "relative_path": f"AN NGUYEN/2026-12/originals/{name}", "sha256": "b" * 64}],
        )
    _capture_settled(
        store,
        "dg_qty",
        thread_id="g5402324928935037742",
        display_name="AN NGUYÊN-Xưởng In Vải-IN PHÚC THANH",
        text="@In Phúc Thanh in giúp e mỗi file 1 tấm nha",
    )
    assert engine.order_intake.poll()
    r = rows(store)[0]
    assert r["state"] == "awaiting_evidence"
    orders = json.loads(r["payload"])["orders"]
    assert len(orders) == 6
    assert all(o["ma_san_pham"] == "MET" and o["so_luong"] == "1" for o in orders)


def test_order_sync_retries_transport_error_on_evidence_upload(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace
    import httpx

    order_sync, slip_sync, order_screenshot = _load_live_zalo_modules("order_sync", "slip_sync", "order_screenshot")

    policy_file = tmp_path / "policy.json"
    policy_file.write_text("{}", encoding="utf-8")

    def _run_case(post_effects):
        posts = []

        class _FakeResponse:
            def __init__(self, status_code, body=None, url="http://hub/test"):
                self.status_code = status_code
                self._body = body or {}
                self.request = httpx.Request("POST", url)

            def json(self):
                return self._body

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise httpx.HTTPStatusError("err", request=self.request, response=self)

        class _FakeHTTP:
            def post(self, url, **kwargs):
                posts.append((url, kwargs))
                if "/order-policy" in url:
                    return _FakeResponse(200, {"scope": {"enabled_after": 1}}, url=url)
                nxt = post_effects.pop(0)
                if isinstance(nxt, Exception):
                    raise nxt
                return _FakeResponse(nxt, {}, url=url)

            def get(self, url, **kwargs):
                return _FakeResponse(
                    200,
                    {"job": {"id": "run-ev-1", "reference": "INTAKE-run", "messages": [{"message_id": "m1"}]}},
                    url=url,
                )

        reader = SimpleNamespace(
            cfg={"account": "zalo-personal-1", "order_policy_file": str(policy_file), "archive": {"root": str(tmp_path)}},
            home=tmp_path,
            http=_FakeHTTP(),
            last_order_sync=0,
        )
        with patch.dict(sys.modules, {"zalo_desktop.slip_sync": slip_sync, "zalo_desktop.order_screenshot": order_screenshot}):
            with monkeypatch.context() as mp:
                mp.setattr(slip_sync, "synchronize", lambda r: None)
                mp.setattr(order_screenshot, "prepare", lambda msgs, jid, root, state: (msgs, True))
                mp.setattr(order_sync, "save_document", lambda msgs, ref, root, prepared=False: {"directory": str(tmp_path), "pages": [], "source_message_ids": ["m1"]})
                mp.setattr(order_sync, "erp_evidence_png", lambda res: b"\x89PNG\r\n\x1a\nfakepngIEND")
                order_sync.synchronize(reader)
        return [p for p in posts if "/order-evidence/" in p[0]]

    # 1) RemoteProtocolError once -> retries with Connection: close and timeout=60, succeeds without reporting error
    ev_posts = _run_case([httpx.RemoteProtocolError("stale socket"), 200])
    assert len(ev_posts) == 2
    assert all(p[1].get("headers") == {"Connection": "close"} and p[1].get("timeout") == 60 for p in ev_posts)
    assert all("error" not in p[1].get("json", {}) for p in ev_posts)

    # 2) Persistent TransportError -> raises without sending {"error": ...} to Hub
    with pytest.raises(httpx.ReadTimeout):
        _run_case([httpx.ReadTimeout("timeout1"), httpx.ReadTimeout("timeout2")])

    # 3) HTTP 422 -> sends {"error": "EvidenceRejected422"}
    ev422 = None
    try:
        _run_case([422, 200])
    except httpx.HTTPStatusError:
        pass
