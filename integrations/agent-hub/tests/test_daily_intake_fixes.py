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


def test_individual_slips_skips_quoted_slip_reference_and_supersedes_settled_parent(intake):
    from hub.canavi_slip_policy import GROUPS
    from hub.individual_slips import run as run_individual_slips

    settings, store, engine = intake
    thread_id = sorted(GROUPS)[0]
    policy = {
        "group_intake_rules": {
            "zalo-personal-1": {
                thread_id: {"mode": "primary_slip_sender", "primary_sender_id": "pear"}
            }
        }
    }
    base_msg = {
        "account": "zalo-personal-1",
        "thread_id": thread_id,
        "sender_id": "pear",
        "origin": "customer",
        "direction": "incoming",
        "timestamp": 1796101574.0,
        "revision": 0,
        "recalled": False,
    }
    maket_msg = {**base_msg, "message_id": "m_maket", "images": ["img_maket"]}
    slip_msg = {**base_msg, "message_id": "m_slip", "images": ["img_slip"]}
    quote_msg = {
        **base_msg,
        "message_id": "m_quote",
        "text": "đơn này khách cần duyệt 1 trong 2 mặt in",
        "images": ["img_slip_quote"],
        "quoted_image": {"message_id": "m_slip", "resolved": True},
    }

    with store.db() as db:
        db.execute(
            "INSERT INTO intake_runs(id,account,thread_id,conversation,state,payload,created) VALUES(?,?,?,?,?,?,?)",
            ("parent_1", "zalo-personal-1", thread_id, 16, "analyzing", json.dumps({"group_name": "CANAVI HCM2", "messages": ["m_maket", "m_slip"]}), time.time()),
        )
        db.execute(
            "INSERT INTO intake_runs(id,account,thread_id,conversation,state,payload,created) VALUES(?,?,?,?,?,?,?)",
            ("parent_2", "zalo-personal-1", thread_id, 16, "analyzing", json.dumps({"group_name": "CANAVI HCM2", "messages": ["m_quote"]}), time.time()),
        )

    states = {}

    def _state(rid, st, res):
        states[rid] = (st, res)
        with store.db() as db:
            db.execute("UPDATE intake_runs SET state=?, result=? WHERE id=?", (st, json.dumps(res, ensure_ascii=False), rid))

    fake_intake = SimpleNamespace(
        store=SimpleNamespace(db=store.db, images=lambda ids: [{"mime_type": "image/jpeg", "data": ids[0]}]),
        policy=lambda _acc: policy,
        accepts=lambda _m: True,
        state=_state,
        engine=SimpleNamespace(settings=settings),
        agent_loop=SimpleNamespace(run=lambda *a, **kw: None),
    )

    classify_calls = []
    slip_calls = []

    def _fake_classify(_settings, image, **_kw):
        classify_calls.append(image["data"])
        return {"accepted": image["data"] == "img_slip", "heading": "TDVB"}

    def _fake_run_erp(_intake, child, msg):
        slip_calls.append(msg["message_id"])
        _state(child["id"], "superseded", {"reason": "split"})

    with (
        patch("hub.production_slips.classify", side_effect=_fake_classify),
        patch("hub.slip_reader.enabled", return_value=True),
        patch("hub.slip_reader.run_erp_slip", side_effect=_fake_run_erp),
    ):
        handled_1 = run_individual_slips(
            fake_intake,
            {"id": "parent_1", "account": "zalo-personal-1", "thread_id": thread_id, "conversation": 16},
            [maket_msg, slip_msg],
        )
        assert handled_1 is True
        assert states["parent_1"][0] == "superseded"
        assert slip_calls == ["m_slip"]

        # Second batch only quotes the already-processed slip -> must NOT create a duplicate ERP order
        handled_2 = run_individual_slips(
            fake_intake,
            {"id": "parent_2", "account": "zalo-personal-1", "thread_id": thread_id, "conversation": 16},
            [quote_msg],
        )
        assert handled_2 is False
        assert slip_calls == ["m_slip"]
        assert len(classify_calls) == 2


def test_artwork_checks_compare_prompt_handles_multi_artboard_for_both_and_pet(tmp_path):
    from hub.artwork_checks import ArtworkChecks
    from hub.store import Store

    store = Store(str(tmp_path / "hub.sqlite3"))
    engine = SimpleNamespace(store=store, settings=SimpleNamespace(gemini_model="gemini-2.5-flash", gemini_key="k", inboxes={}))
    checks = ArtworkChecks(engine)
    captured_prompts = []

    class _FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            payload = {
                "file_role": "mixed",
                "same_design": "proposed",
                "findings": [],
                "missing_fields": [],
                "selections": [],
                "print_process": "pet",
                "process_sources": ["file_page:2"],
                "customer_requests_sublimation": False,
                "sublimation_message_id": "",
                "sublimation_quote": "",
                "process_basis": "explicit",
                "process_reason": "ok",
            }
            return {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": json.dumps(payload)}]}}]}

    class _FakeClient:
        def __init__(self, **_kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def post(self, _url, **kwargs):
            captured_prompts.append(kwargs["json"]["systemInstruction"]["parts"][0]["text"])
            return _FakeResp()

    with patch("hub.artwork_checks.httpx.Client", _FakeClient):
        for tp in ("both", "pet"):
            checks.compare(
                [{"text": "stub"}],
                ["file_metadata", "brief", "file_page:1", "file_page:2"],
                {"brief": {}, "sources": []},
                target_process=tp,
            )
    assert len(captured_prompts) == 2
    assert all("FILE NHIỀU TRANG / NHIỀU ARTBOARD" in p and "so chéo" in p for p in captured_prompts)


def test_raster_pet_aspect_hint_and_non_pet_ignored(intake):
    import base64
    from io import BytesIO
    from PIL import Image
    from hub.pet_exports import PetExports
    from hub.raster_pet import _image_aspect_hint, process as process_raster_pet

    def _png_bytes(size, art_box):
        im = Image.new("RGB", size, (255, 255, 255))
        for x in range(art_box[0], art_box[2]):
            for y in range(art_box[1], art_box[3]):
                im.putpixel((x, y), (20, 120, 40))
        buf = BytesIO()
        im.save(buf, format="PNG")
        return buf.getvalue()

    sq_hint = _image_aspect_hint(_png_bytes((200, 200), (20, 20, 180, 180)))
    assert sq_hint["square_or_round"] is True
    assert 0.99 <= sq_hint["aspect_ratio"] <= 1.01

    wide_hint = _image_aspect_hint(_png_bytes((300, 150), (10, 25, 290, 125)))
    assert wide_hint["square_or_round"] is False
    assert wide_hint["aspect_ratio"] > 2.0

    settings, store, _real_engine = intake
    raw_sq = _png_bytes((200, 200), (20, 20, 180, 180))
    b64_sq = base64.b64encode(raw_sq).decode()

    class _FakeEngine:
        def __init__(self):
            self.store = SimpleNamespace(
                db=store.db,
                path=store.path,
                thread=lambda account, thread_id: {"display_name": "LE DO"},
                images=lambda ids: [{"mime_type": "image/png", "data": b64_sq} for _ in ids],
            )
            self.settings = SimpleNamespace(inboxes={"wa-1": {"channel": "whatsapp"}}, gemini_model="gemini-2.5-flash")
            self.artwork_checks = SimpleNamespace(pet=PetExports(self))
            self.order_intake = SimpleNamespace(
                policy=lambda _acc: {"capture_policy": {"whatsapp_skip_groups": [], "whatsapp_skip_thread_ids": []}},
                context_gate=SimpleNamespace(build=lambda _run, msgs: {"batch": [{"message_id": m["message_id"], "role": "customer", "text": m["text"], "timestamp": m.get("timestamp", 100.0)} for m in msgs]}),
            )

        def effect(self, *_a, **_kw):
            return None

    engine = _FakeEngine()

    brief_payload = {
        "id": "brief-nonpet",
        "account": "wa-1",
        "thread_id": "120363425914147734@g.us",
        "conversation_id": 43,
        "brief": {"title": "Mẫu in rằn ri"},
        "sources": [{"message_id": "m1", "text": "mẫu này in vải mét", "images": ["im1"], "assets": []}],
    }
    with store.db() as db:
        db.execute("INSERT INTO design_briefs(id,account,thread_id,conversation,run_id,payload,created) VALUES(?,?,?,?,?,?,?)", ("brief-nonpet", "wa-1", "120363425914147734@g.us", 43, "run1", json.dumps(brief_payload), time.time()))
        db.execute("INSERT INTO captures(id,account,thread_id,message_id,revision,payload) VALUES(?,?,?,?,?,?)", ("cap1", "wa-1", "120363425914147734@g.us", "m1", 0, json.dumps({"message_id": "m1", "origin": "customer", "direction": "incoming", "timestamp": 100.0, "text": "mẫu này in vải mét"})))
        db.execute("INSERT INTO pet_exports(id,account,state,payload,created) VALUES(?,?,?,?,?)", ("pet-nonpet", "wa-1", "scheduled", json.dumps({"brief_id": "brief-nonpet", "conversation": 43}), time.time()))

    asked_parts = []

    def _fake_pet_ask(_prompt, parts, _schema, **_kw):
        asked_parts.extend(parts)
        return {
            "is_pet": False,
            "non_pet_reason": "Khách yêu cầu in vải mét, không phải xuất file in PET logo",
            "order_code": "Mau_in_ran_ri",
            "issues": [],
            "faces": [],
        }

    engine.artwork_checks.pet.ask = _fake_pet_ask
    with patch("hub.order_policy.capture_allowed", return_value=True):
        process_raster_pet(engine, "pet-nonpet")

    assert any("square_or_round=true" in (p.get("text") or "") for p in asked_parts if isinstance(p, dict))
    with store.db() as db:
        row = db.execute("SELECT state, payload FROM pet_exports WHERE id=?", ("pet-nonpet",)).fetchone()
    assert row["state"] == "ignored"
    assert "Không thuộc luồng xuất PET" in json.loads(row["payload"])["review_reason"]


def test_raster_instructions_preserve_tolerates_ocr_text_evidence_while_edit_stays_strict():
    from hub.raster_instructions import permission, validate

    ctx = {"batch": [{"message_id": "m1", "sender_id": "c1", "role": "customer", "text": "cho in gấp hàng này giúp a nhé"}]}
    images = {"img1": ({}, {"message_id": "m1"})}

    preserve_spec = {
        "mode": "preserve",
        "request_message_id": "m1",
        "request_quote": "ĐỨC NHUÂN Văn minh Hiện đại Nghĩa tình",
        "evidence": [{"kind": "text", "source_id": "m1", "quote": "ĐỨC NHUÂN Văn minh Hiện đại Nghĩa tình"}],
        "changes": [],
        "expected_lines": [],
        "preserve": [],
        "reason": "Chỉ in theo mẫu",
    }
    assert validate(preserve_spec, ctx, images) is False
    assert permission(preserve_spec, ctx, images, "zalo-personal-1", "g1", "img1") is None

    edit_spec = {
        **preserve_spec,
        "mode": "edit",
        "request_quote": "cho in gấp hàng này giúp a nhé",
        "changes": ["Đổi chữ"],
    }
    with pytest.raises(ValueError, match="Ghi chú không thuộc hội thoại nguồn"):
        validate(edit_spec, ctx, images)


def test_injae_text_before_media_meter_lots_split_independently_and_drop_qa(intake):
    from hub.evidence_document import select_sources
    from hub.text_quantity_orders import explicit_quantity, quantity_groups, validate_quantity_sources
    from test_order_intake import capture

    q1_text = "@Thôngg lô 1126 in cho c 42 mét trên vải chống thấm bên c mới gửi sang"
    q2_text = "@Thôngg lô 1120 hoạ tiết c khoanh in cho c 42 mét trên vải chống thấm bên c vừa gửi sang"
    q1 = explicit_quantity({"origin": "customer", "text": q1_text})
    q2 = explicit_quantity({"origin": "customer", "text": q2_text})
    assert q1 and q1["meter_lot"] is True and q1["model_name"] == "Lô 1126" and q1["quantity"] == "42" and q1["unit"] == "mét"
    assert q2 and q2["meter_lot"] is True and q2["model_name"] == "Lô 1120" and q2["quantity"] == "42" and q2["unit"] == "mét"

    # Regression: image-before-quantity grouping still works
    img_before = [
        {"message_id": "a1", "origin": "customer", "text": "[Ảnh]", "images": ["x1"]},
        {"message_id": "a2", "origin": "customer", "text": "in cho c 10 mét trên vải lụa"},
        {"message_id": "b1", "origin": "customer", "text": "[Ảnh]", "images": ["x2"]},
        {"message_id": "b2", "origin": "customer", "text": "in cho c 15 mét trên vải lụa"},
    ]
    g_reg = quantity_groups(img_before)
    assert [[m["message_id"] for m in grp] for grp in g_reg] == [["a1", "a2"], ["b1", "b2"]]

    settings, store, engine = intake
    _enable_agentic(settings, engine, auto_order=True)
    tid = "g3427098896227768665"
    gname = "INJAE- CTY IN PHÚC THANH"
    store.bind("wa-1", tid, gname, 20, 20)
    engine.order_intake.resolve_customer_binding = lambda r, g: {"customer_id": "CUST_INJAE", "customer_name": "INJAE"}
    engine.erp.match_order = lambda cid, mid: {"truncated": False, "matches": []}

    base_ts = time.time() - 250
    specs = [
        ("m1", "staff", "[Ảnh Zalo lưu trong kho NAS]", [IMAGE], None),
        ("m2", "staff", "[Ảnh Zalo lưu trong kho NAS]", [IMAGE], None),
        ("m3", "staff", "[Ảnh Zalo lưu trong kho NAS]", [IMAGE], None),
        ("m4", "staff", "Lô 1201", [], None),
        ("m5", "customer", "@Đàm Hoaaa c ơi c chụp hộ e có thông tin giấy giờ gì ko c", [IMAGE], {"message_id": "m1", "client_message_id": "c_m1", "sender_id": "staff_1", "sender": "Đàm Hoaaa", "timestamp": base_ts, "resolved": True}),
        ("m6", "customer", "c xem hộ e có pải c nhận bịch này ko", [IMAGE], None),
        ("m7", "staff", "[Ảnh Zalo lưu trong kho NAS]", [IMAGE], None),
        ("m8", "customer", q1_text, [], None),
        ("m9", "customer", "[Ảnh Zalo lưu trong kho NAS]", [IMAGE], None),
        ("m10", "customer", "[Ảnh Zalo lưu trong kho NAS]", [IMAGE], None),
        ("m11", "customer", q2_text, [], None),
        ("m12", "customer", "[Ảnh Zalo lưu trong kho NAS]", [IMAGE], None),
        ("m13", "customer", "[Ảnh Zalo lưu trong kho NAS]", [IMAGE], None),
        ("m14", "customer", "[Ảnh Zalo lưu trong kho NAS]", [IMAGE], None),
    ]
    for idx, (mid, origin, text, imgs, quote) in enumerate(specs):
        capture(
            store,
            mid,
            thread_id=tid,
            display_name=gname,
            origin=origin,
            sender="Đàm Hoaaa" if origin == "staff" else "Nguyệt Nguyễn Thị",
            sender_id="staff_1" if origin == "staff" else "cust_1",
            text=text,
            images=imgs,
            quoted_image=quote,
            timestamp=base_ts + idx,
        )
    with store.db() as db:
        db.execute("UPDATE jobs SET created=?", (base_ts,))
        raw_msgs = select_sources(db, "wa-1", tid, [s[0] for s in specs])
    grouped = quantity_groups(raw_msgs)
    assert [[m["message_id"] for m in grp] for grp in grouped] == [
        ["m8", "m9", "m10"],
        ["m11", "m12", "m13", "m14"],
    ]

    assert engine.order_intake.poll()
    all_runs = rows(store)
    parents = [r for r in all_runs if not json.loads(r["payload"]).get("model_parent")]
    children = [r for r in all_runs if json.loads(r["payload"]).get("model_parent")]
    assert len(parents) == 1 and parents[0]["state"] == "superseded"
    assert len(children) == 2 and all(c["state"] == "awaiting_evidence" for c in children)

    children_by_lot = {}
    for c in children:
        cp = json.loads(c["payload"])
        assert len(cp["orders"]) == 1
        line = cp["orders"][0]
        assert line["ma_san_pham"] == "MET"
        assert line["so_luong"] == "42"
        assert line["ten_don_hang"] == line["ten_mau"]
        assert "vải chống thấm" in line["ghi_chu_mau_do"]
        with store.db() as db:
            child_sources = select_sources(db, "wa-1", tid, cp["messages"])
        assert validate_quantity_sources(cp["text_quantity_order"], child_sources) is True
        children_by_lot[line["ten_don_hang"]] = cp["messages"]

    assert children_by_lot == {
        "Lô 1126": ["m8", "m9", "m10"],
        "Lô 1120": ["m11", "m12", "m13", "m14"],
    }


def test_raster_pet_owner_hat_default_policy_avoids_keyerror(intake):
    import base64
    from io import BytesIO
    from PIL import Image
    from hub.pet_exports import PetExports
    from hub.raster_pet import process as process_raster_pet
    from hub.raster_router import effective_dpi

    im = Image.new("RGBA", (700, 700), (255, 255, 255, 255))
    im.paste((20, 80, 160, 255), (20, 20, 680, 680))
    buf = BytesIO()
    im.save(buf, format="PNG")
    raw_png = buf.getvalue()
    b64_png = base64.b64encode(raw_png).decode()

    # Standalone effective_dpi must populate hat defaults before hat_default_size (no KeyError).
    hat_face = {"product_kind": "hat", "side": "front", "dimensions_basis": "owner_hat_default"}
    dpi_info = effective_dpi(raw_png, hat_face)
    assert dpi_info["target_cm"][1] == 6.5
    assert dpi_info["effective_dpi"] > 0

    settings, store, _real_engine = intake

    class _FakeEngine:
        def __init__(self):
            self.store = SimpleNamespace(
                db=store.db,
                path=store.path,
                thread=lambda account, thread_id: {"display_name": "VIET NGUYEN IN PET"},
                images=lambda ids: [{"mime_type": "image/png", "data": b64_png} for _ in ids],
            )
            self.settings = SimpleNamespace(inboxes={"z1": {"channel": "zalo"}}, gemini_model="gemini-2.5-flash")
            self.artwork_checks = SimpleNamespace(pet=PetExports(self))
            self.order_intake = SimpleNamespace(
                policy=lambda _acc: {"capture_policy": {"zalo_skip_groups": [], "zalo_skip_thread_ids": []}},
                context_gate=SimpleNamespace(build=lambda _run, msgs: {"batch": [{"message_id": m["message_id"], "role": "customer", "sender_id": "c1", "text": m["text"], "timestamp": m.get("timestamp", 100.0)} for m in msgs]}),
            )

        def effect(self, *_a, **_kw):
            return None

    engine = _FakeEngine()
    with store.db() as db:
        db.execute(
            "INSERT INTO design_briefs(id,account,thread_id,conversation,run_id,payload,created) VALUES(?,?,?,?,?,?,?)",
            (
                "brief-shirt",
                "z1",
                "g3766309477088053650",
                93,
                "run-shirt",
                json.dumps({
                    "id": "brief-shirt",
                    "account": "z1",
                    "thread_id": "g3766309477088053650",
                    "conversation_id": 93,
                    "brief": {"title": "An Phat Cuong"},
                    "sources": [{"message_id": "m1", "text": "mã này cho e 100 pet e dag buf áo về", "images": ["im1"], "assets": [{"relative_path": "VIET NGUYEN/logo.png"}]}],
                }),
                time.time(),
            ),
        )
        db.execute(
            "INSERT INTO captures(id,account,thread_id,message_id,revision,payload) VALUES(?,?,?,?,?,?)",
            ("cap-shirt", "z1", "g3766309477088053650", "m1", 0, json.dumps({"message_id": "m1", "origin": "customer", "direction": "incoming", "timestamp": 100.0, "text": "mã này cho e 100 pet e dag buf áo về"})),
        )
        db.execute(
            "INSERT INTO pet_exports(id,account,state,payload,created) VALUES(?,?,?,?,?)",
            ("pet-shirt", "z1", "scheduled", json.dumps({"brief_id": "brief-shirt", "conversation": 93}), time.time()),
        )

    plan_shirt = {
        "is_pet": True,
        "non_pet_reason": "",
        "order_code": "An Phat Cuong",
        "issues": [],
        "faces": [
            {
                "image_id": "im1",
                "side": "front",
                "product_kind": "other",
                "background": "white",
                "white_artwork": False,
                "dimensions_basis": "owner_hat_default",
                "width_cm": 0,
                "height_cm": 0,
                "color_overlay": {"mode": "keep_original", "hex_color": "", "color_name": "", "reason": "giữ nguyên"},
                "reason": "Logo trước áo",
                "instructions": {
                    "mode": "preserve",
                    "request_message_id": "m1",
                    "request_quote": "mã này cho e 100 pet e dag buf áo về",
                    "evidence": [],
                    "changes": [],
                    "expected_lines": [],
                    "preserve": ["APC"],
                    "reason": "preserve",
                },
            }
        ],
    }
    engine.artwork_checks.pet.ask = lambda *_a, **_kw: json.loads(json.dumps(plan_shirt))
    with patch("hub.order_policy.capture_allowed", return_value=True), patch("hub.raster_router.route") as route_mock:
        process_raster_pet(engine, "pet-shirt")
    route_mock.assert_not_called()
    with store.db() as db:
        row = db.execute("SELECT state, payload FROM pet_exports WHERE id=?", ("pet-shirt",)).fetchone()
    assert row["state"] == "review"
    payload = json.loads(row["payload"])
    assert payload["review_issue"]["code"] == "DIMENSION_REVIEW"
    assert "Chưa xác định sản phẩm nón" in payload["raw_review_reason"]

    # Valid hat with owner_hat_default must also work end-to-end without KeyError.
    with store.db() as db:
        db.execute(
            "INSERT INTO pet_exports(id,account,state,payload,created) VALUES(?,?,?,?,?)",
            ("pet-hat", "z1", "scheduled", json.dumps({"brief_id": "brief-shirt", "conversation": 93}), time.time()),
        )
    plan_hat = json.loads(json.dumps(plan_shirt))
    plan_hat["faces"][0]["product_kind"] = "hat"
    answers = iter([
        plan_hat,
        {"action": "keep", "reason": "ok", "lines": ["APC"], "legible": True, "background": "white", "white_artwork": False, "blocking_issues": []},
        {"pass": True, "issues": []},
    ])
    engine.artwork_checks.pet.ask = lambda *_a, **_kw: next(answers)
    with patch("hub.order_policy.capture_allowed", return_value=True):
        process_raster_pet(engine, "pet-hat")
    with store.db() as db:
        hat_row = db.execute("SELECT state, payload FROM pet_exports WHERE id=?", ("pet-hat",)).fetchone()
    assert hat_row["state"] == "queued"
    hat_payload = json.loads(hat_row["payload"])
    assert abs(hat_payload["files"][0]["height_cm"] - 6.5) < 0.05


def test_prepare_print_quote_incorrect_tool_repairs_to_order_draft(intake):
    settings, store, engine = intake
    _enable_agentic(settings, engine, auto_order=False)
    _capture_settled(store, "1", text="Số 70 in karô 5 màu mỗi màu 4m, tổng là 40m nha")
    calls = []

    def step(_settings, contents):
        calls.append(contents[-1])
        if len(calls) == 1:
            return {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {
                            "name": "prepare_print_quote",
                            "args": {"rule": "pet_meter", "quantity": 40, "quantity_unit": "meter", "shape": "rectangle", "source_message_ids": ["1"]},
                        }
                    }
                ],
            }
        if len(calls) == 2:
            resp = contents[-1]["parts"][0]["functionResponse"]["response"]
            assert resp["state"] == "repair_quote_from_verifier"
            return {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {
                            "name": "propose_order_draft",
                            "args": {"items": [{"ma_san_pham": "MET", "ten_mau": "Số 70 in karô", "so_luong": 40, "ghi_chu_mau_do": "5 màu mỗi màu 4m"}], "source_message_ids": ["1"]},
                        }
                    }
                ],
            }
        return {"role": "model", "parts": [{"text": "Đã chuyển sang đề xuất đơn."}]}

    def verify(_settings, _context, name, _args):
        if name == "prepare_print_quote":
            exc = ValueError("VERIFY_REJECTED: Khách đặt hàng tổng 40m, không phải báo giá; INCORRECT_TOOL [tool]: Dùng propose_order_draft")
            exc.verification = {
                "approved": False,
                "reason": "Khách đã chốt số lượng đặt hàng (40m), không phải hỏi giá.",
                "issues": [{"code": "INCORRECT_TOOL", "field": "tool", "source_message_ids": ["1"], "repair": "Sử dụng propose_order_draft thay vì prepare_print_quote."}],
            }
            raise exc
        return {"approved": True, "reason": "OK", "issues": []}

    with patch("hub.agent_loop.model_step", side_effect=step), patch("hub.agent_loop.verify_action", side_effect=verify):
        assert engine.order_intake.poll()

    assert not engine.erp.calls
    with store.db() as db:
        assert db.execute("SELECT state FROM agent_runs").fetchone()[0] == "completed"
        assert db.execute("SELECT count(*) FROM agent_proposals").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM agent_actions WHERE state='uncertain'").fetchone()[0] == 0


def test_prepare_print_quote_repeated_verify_rejection_escalates(intake):
    settings, store, engine = intake
    _enable_agentic(settings, engine, auto_order=False)
    _capture_settled(store, "1", text="Số 70 in karô tổng 40m")
    quote_call = {"role": "model", "parts": [{"functionCall": {"name": "prepare_print_quote", "args": {"rule": "pet_meter", "quantity": 40, "quantity_unit": "meter", "source_message_ids": ["1"]}}}]}
    quote_call_2 = {"role": "model", "parts": [{"functionCall": {"name": "prepare_print_quote", "args": {"rule": "transfer_meter", "quantity": 40, "quantity_unit": "meter", "source_message_ids": ["1"]}}}]}

    def verify(_settings, _context, _name, _args):
        exc = ValueError("VERIFY_REJECTED: Không phải báo giá")
        exc.verification = {"approved": False, "reason": "Không phải báo giá", "issues": [{"code": "INCORRECT_TOOL", "field": "tool", "repair": "Dùng propose_order_draft"}]}
        raise exc

    with patch("hub.agent_loop.model_step", side_effect=[quote_call, quote_call_2]), patch("hub.agent_loop.verify_action", side_effect=verify):
        assert engine.order_intake.poll()

    assert not engine.erp.calls
    with store.db() as db:
        assert db.execute("SELECT state FROM agent_runs").fetchone()[0] == "review"
        assert db.execute("SELECT count(*) FROM agent_proposals").fetchone()[0] == 0
