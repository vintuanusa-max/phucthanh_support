"""Owner policy: explicit customer text quantity creates a new ERP order without AI."""
import json
import re
import unicodedata
from hub.quote_conversation_evidence import fingerprint

METER_AMOUNT = r'(?<![\w.,])\d+(?:[.,]\d+)*\s*(?:mét|met|m)\b'
MEDIA_TAG_RE = re.compile(r'\[(?:file|ảnh|anh|tệp|tep|video|tài liệu|tai lieu)\s+(?:zalo|whatsapp|viber)[^\]]*\]', re.I)

def _strip_media_tags(text):
    return MEDIA_TAG_RE.sub(' ', text or '').strip()

def explicit_quantity(message):
    if message.get('origin')!='customer' or message.get('revision') or message.get('recalled'):return None
    from hub.sample_erp_policy import quantity as sample_quantity
    sample=sample_quantity(message)
    if sample:return sample
    from hub.color_quantity import parse
    breakdown=parse(message)
    if breakdown is not None:return None if breakdown.get('invalid') else breakdown
    text=_strip_media_tags(unicodedata.normalize('NFC',message.get('text',''))).casefold()
    if re.search(METER_AMOUNT, text):
        # A standalone production request is a quantity. Widths, alternatives
        # and mixed instructions need review before any sibling line is sent.
        meter = re.fullmatch(
            r'\s*(?:làm|in|chạy|đặt|lấy|sl|số lượng)\s*:?\s*'
            r'([1-9]\d*(?:\.\d{3})*|0)(?:,(\d{1,2}))?\s*(mét|met|m)'
            r'(?:\s+(?:ạ|nha|nhé|nhe))?[.!]?\s*', text)
        if not meter:
            # Production length followed by fabric/lot context, e.g. INJAE.
            # One meter amount only; questions, alternatives and corrections stay review.
            ambiguous = re.search(r'\?|\b(không|chưa|khoan|đừng|hủy|huỷ|nếu|hoặc|hay|bù|thêm|tổng|thiếu)\b', text)
            if not ambiguous and len(re.findall(METER_AMOUNT, text)) == 1:
                meter = re.fullmatch(
                    r'\s*(?:lô\s+[\w.-]+\s*[:：,-]?\s*)?(?:in|chạy|làm|đặt)\s+'
                    r'([1-9]\d*(?:\.\d{3})*|0)(?:,(\d{1,2}))?\s*(mét|met|m)'
                    r'\s+trên\s+[^\n]+\s*', text)
            if not meter and not ambiguous and len(re.findall(METER_AMOUNT, text)) == 1:
                # Natural customer request: mentions, deadline and fabric notes
                # may surround the quantity. Bind amount to a production verb,
                # not to dates, lot IDs, fabric widths or image dimensions.
                meter = re.search(
                    r'\b(?:in(?:\s+vải(?=\s+cho\b))?|chạy|làm|đặt|lấy)\s+'
                    r'(?:(?:hộ|giúp|giùm|dùm|cho|em|e|anh|a|chị|c|mình|tôi|bên)\s+)*'
                    r'([1-9]\d*(?:\.\d{3})*|0)(?:,(\d{1,2}))?\s*(mét|met|m)\b'
                    r'(?!\s*(?:[x×]|ngang\b|rộng\b|cao\b|dài\b))', text)
            if not meter:
                return None
        from decimal import Decimal
        amount = Decimal(meter[1].replace('.', '') + '.' + (meter[2] or '0'))
        if not 0 < amount <= 1000000:
            return None
        lot = re.search(r'\blô\s+([\w.-]+)', text, re.I)
        if lot:
            lot_label = 'Lô ' + lot.group(1)
            clean_note = re.sub(r'^\s*@\S+(?:\s+@\S+)*\s*', '', unicodedata.normalize('NFC', message.get('text', '')).strip()).strip()
            return {
                'quantity': format(amount.normalize(), 'f'),
                'unit': 'mét',
                'model_name': lot_label,
                'line_note': clean_note,
                'meter_lot': True,
            }
        return {'quantity':format(amount.normalize(), 'f'), 'unit':'mét'}
    from hub.quantity_review import folded
    if re.fullmatch(r'\s*(?:(?:lam|len|in|ve)\s+mau|mau\s+gap)(?:\s+(?:gap|giup|em|e|anh|chi|nha|nhe|a))*[.!]?\s*',folded(text)):
        return {'quantity':'2','unit':'cái','sample_default':True}
    # Explicit additive stock/new-production allocation, one sample and one total.
    allocation=re.fullmatch(r'\s*([1-9]\d*(?:\.\d{3})*)\s*(?:cái|c)?\s*hàng\s+(?:có\s+)?sẵn\s*\+\s*([1-9]\d*(?:\.\d{3})*)\s*(?:cái|c)?\s*(?:sx|sản\s+xuất)\s+mới\s*[.!]?\s*',text)
    if allocation:
        stock,new=(int(x.replace('.','')) for x in allocation.groups())
        if stock+new<=1000000:
            return {'quantity':str(stock+new),'unit':'cái','model_name':'Đơn theo tin khách (cái)',
                    'line_note':f'{stock} hàng sẵn + {new} sản xuất mới'}
    from hub.quantity_review import described_quantity
    described=described_quantity(text)
    if described:return described
    additional=re.fullmatch(r'\s*chot them\s+(?:mau\s+nay\s+)?([1-9]\d*(?:\.\d{3})*)\s*(?:cai|chiec|non)(?:\s+(?:nay|nua|nha|nhe|a))*[.!]?\s*',__import__('hub.quantity_review',fromlist=['folded']).folded(text))
    if additional and int(additional[1].replace('.',''))<=1000000:
        return {'quantity':additional[1].replace('.',''),'unit':'cái'}
    each=re.fullmatch(r'\s*(?:(?:in|làm|đặt|lấy)\s+)?mỗi\s+mẫu\s*[:：]?\s*([1-9]\d*(?:\.\d{3})*)\s*(cái|chiếc|tấm|c)\s*(?:ạ|nha|nhé|nhe)?[.!]?\s*',text)
    if each:
        amount=int(each[1].replace('.',''))
        if amount<=1000000:return {'quantity':str(amount),'unit':{'c':'cái'}.get(each[2],each[2]),'per_image':True}
    if not re.search(r'\?|\b(không|ko|kh|chưa|khoan|đừng|hủy|huỷ|nếu|hoặc|hay|báo giá|bao nhiêu)\b',text):
        each_file=re.search(r'\bmỗi\s+file\s*[:：]?\s*([1-9]\d*(?:\.\d{3})*)\s*(tấm|cái|chiếc|bộ|c)\b',text)
        if each_file and re.search(r'\b(in|làm|đặt|lấy|chạy|ra)\b',text):
            amount=int(each_file[1].replace('.',''))
            if amount<=1000000:return {'quantity':str(amount),'unit':{'c':'cái'}.get(each_file[2],each_file[2]),'per_file':True}
    if re.search(r'\?|\b(không|ko|kh|chưa|khoan|đừng|hủy|huỷ|nếu|tổng|còn|thiếu|bù|mỗi|hoặc|hay|đã|giao|nhận|thêm)\b|[x×]\s*\d',text) or re.search(r'\b(?:dc|duoc)\s*(?:k|ko|kh|khong)\b|\bco\s+the\b|\bthem\b',folded(text),re.I):return None
    # Owner policy: dots never represent decimals in customer quantities.
    text=text.replace('.','')
    bare_quantity=re.fullmatch(r'\s*[1-9]\d*\s*(?:cặp|cái|chiếc|tấm|bộ|áo|nón|logo|pet|c)\s*(?:hàng\s+(?:có\s+)?sẵn\s*)?(?:ạ|nha|nhé|nhe)?[.!]?\s*',text)
    if not bare_quantity and not re.search(r'\b(in|đặt|làm|lấy|chạy|ra|giúp|giùm|dùm|sl|số lượng)\b',text):return None
    matches=re.findall(r'(?<![\w.,])([1-9]\d*)\s*(cặp|cái|chiếc|tấm|bộ|áo|nón|logo|pet|c)\b',text)
    if not matches:
        bare=re.fullmatch(r'\s*(?:sl|số lượng)\s*[:：]?\s*([1-9]\d*)\s*(?:ạ|nha|nhé|nhe)?[.!]?\s*',text)
        if not bare:
            bare=re.fullmatch(r'\s*(?:làm|in|đặt|lấy)\s+(?:cho\s+)?(?:em|anh|chị|c|mình|tôi)\s+([1-9]\d*)\s*(?:cái)?\s*(?:ạ|nha|nhé|nhe)?[.!]?\s*',text)
        if bare:matches=[(bare[1],'chưa ghi đơn vị')]
    if len(matches)!=1:return None
    amount=int(matches[0][0])
    if amount>1000000:return None
    unit={'c':'cái','pet':'cái'}.get(matches[0][1],matches[0][1])
    return {'quantity':str(amount),'unit':unit}

def uncovered_quantities(messages):
    """Never silently consume quantity-bearing customer text as mere context."""
    from hub.color_quantity import parse as parse_color
    result=[]
    for m in messages:
        if m.get('origin')!='customer' or m.get('revision') or m.get('recalled'):continue
        text=_strip_media_tags(unicodedata.normalize('NFC',m.get('text',''))).casefold()
        candidate=re.search(r'(?<!\w)\d[\d.,]*\s*(?:cặp|cái|chiếc|tấm|bộ|áo|nón|logo|pet|c)\b|\b(?:sl|số lượng)\s*[:：]?\s*\d',text)
        meter_request = re.search(METER_AMOUNT, text) and re.search(r'\b(?:làm|in|chạy|đặt|lấy|sl|số lượng)\b', text)
        color_err = isinstance(parse_color(m), dict) and parse_color(m).get('invalid')
        if (candidate or meter_request or color_err) and not explicit_quantity(m):result.append(m['message_id'])
    return result

def _is_customer_media(m):
    return (
        m.get('origin') == 'customer'
        and not m.get('recalled')
        and not m.get('revision')
        and not m.get('quoted_image')
        and bool(m.get('images') or m.get('assets') or m.get('attachments'))
    )


def _is_text_before_media(messages, q_idxs):
    if len(q_idxs) < 2:
        return False
    if not any(_is_customer_media(m) for m in messages[q_idxs[-1] + 1:]):
        return False
    for idx, qi in enumerate(q_idxs):
        end = q_idxs[idx + 1] if idx + 1 < len(q_idxs) else len(messages)
        if not any(_is_customer_media(m) for m in messages[qi + 1:end]):
            return False
    return True


def quantity_groups(messages):
    from hub.color_quantity import groups
    selected=[explicit_quantity(m) for m in messages if explicit_quantity(m)]
    if selected and all(q.get('model_name') and not q.get('meter_lot') for q in selected):return groups(messages)
    q_idxs=[i for i,m in enumerate(messages) if explicit_quantity(m)]
    if _is_text_before_media(messages, q_idxs):
        return [messages[qi:(q_idxs[k + 1] if k + 1 < len(q_idxs) else len(messages))] for k, qi in enumerate(q_idxs)]
    result=[];current=[];has_quantity=False
    for m in messages:
        media=bool(m.get('images') or m.get('assets') or m.get('quoted_image') or m.get('quoted_file') or m.get('attachments')) and not m.get('recalled')
        if media and has_quantity:
            result.append(current);current=[];has_quantity=False
        current.append(m)
        has_quantity |= bool(explicit_quantity(m))
    if current:result.append(current)
    return [g for g in result if sum(bool(explicit_quantity(m)) for m in g)==1]



def source_proof(messages):
    import hashlib,base64
    return {m['message_id']:{'digest':fingerprint(m),'images':[hashlib.sha256(base64.b64decode(im['data'])).hexdigest() for im in m.get('images',[])]} for m in messages}

def customer_image_sources(messages):
    """One original customer photo = one sample. Staff/quoted images are not samples."""
    import hashlib,base64
    out=[];seen=set()
    for m in messages:
        if m.get('origin')!='customer' or m.get('revision') or m.get('recalled') or m.get('quoted_image'):continue
        images=m.get('images',[])
        if m.get('conversation_screenshot'):images=images[:-1]
        for index,im in enumerate(images):
            digest=hashlib.sha256(base64.b64decode(im['data'])).hexdigest()
            if digest in seen:continue
            seen.add(digest);out.append({'message_id':m['message_id'],'image_index':index,'sha256':digest})
    return out

def customer_file_sources(messages):
    """One original customer file = one item line when customer orders per file."""
    out=[];seen=set()
    for m in messages:
        if m.get('origin')!='customer' or m.get('revision') or m.get('recalled') or m.get('quoted_file'):continue
        for a in m.get('assets',[]):
            if a.get('kind')!='file':continue
            aid=str(a.get('id') or a.get('name') or '')
            key=(m['message_id'],aid)
            if key in seen:continue
            seen.add(key)
            out.append({'message_id':m['message_id'],'asset_id':aid,'name':str(a.get('name') or 'file')})
    return out


def quantity_lines(quantity,run_id,photos,extra_notes='',files=None,thread_id=''):
    if quantity.get('per_file'):
        if not 1<=len(files or [])<=30:raise ValueError('Cần 1–30 file khách gửi để tạo dòng theo mỗi file')
        from pathlib import Path
        return [{'ma_san_pham':'MET' if thread_id=='g5402324928935037742' else None,
                 'ten_mau':Path(f['name']).stem or f['name'],
                 'so_luong':quantity['quantity'],
                 'ghi_chu_mau_do':'File: '+f['name'],
                 'print_position_group':'each-file:'+run_id} for f in files]
    if quantity.get('per_image'):
        if not 1<=len(photos)<=30:raise ValueError('Cần 1–30 ảnh khách gửi để tạo dòng theo mỗi mẫu')
        return [{'ma_san_pham':None,'ten_mau':'Mẫu theo ảnh khách '+str(i+1),
                 'so_luong':quantity['quantity'],'ghi_chu_mau_do':'',
                 'print_position_group':'each-image:'+run_id} for i in range(len(photos))]
    note = ('Lên mẫu — 2 cái theo quy tắc chủ xưởng' if quantity.get('sample_default') else quantity.get('line_note',''))
    extra = str(extra_notes or '').strip()
    if extra and not quantity.get('sample_default'):
        note = (note + '\n' + extra).strip() if note else extra
    line = {
        'ma_san_pham': 'VEMAU' if quantity.get('sample_vemau') else ('MET' if quantity.get('unit') == 'mét' else None),
        'ten_mau': ('Lên mẫu' if quantity.get('sample_default') else quantity.get('model_name')) or 'Đơn theo tin khách ('+quantity['unit']+')',
        'so_luong': quantity['quantity'],
        'ghi_chu_mau_do': note,
    }
    if quantity.get('meter_lot') and quantity.get('model_name'):
        line['ten_don_hang'] = quantity['model_name']
    return [line]


def validate_quantity_sources(marker,messages):
    if marker.get('batch_items'):
        items=[{'message_id':m['message_id'],'details':explicit_quantity(m)} for m in messages if explicit_quantity(m)]
        return not uncovered_quantities(messages) and items==marker['batch_items'] and marker['sources']==source_proof(messages)
    if marker.get('operator_decisions'):
        return marker['sources']==source_proof(messages)
    if uncovered_quantities(messages):return False
    quantities=[m for m in messages if explicit_quantity(m)]
    if len(quantities)!=1:return False
    m=quantities[0]
    expected={'quantity':marker['quantity'],'unit':marker['unit']}
    if marker.get('model_name'):expected.update(model_name=marker['model_name'],line_note=marker.get('line_note',''))
    if marker.get('per_image'):expected['per_image']=True
    if marker.get('per_file'):expected['per_file']=True
    if marker.get('sample_default'):expected['sample_default']=True
    if marker.get('sample_vemau'):expected['sample_vemau']=True
    if marker.get('meter_lot'):expected['meter_lot']=True
    if explicit_quantity(m)!=expected:return False
    if marker.get('per_image') and (not marker.get('image_sources') or marker['image_sources']!=customer_image_sources(messages)):return False
    if marker.get('per_file') and (not marker.get('file_sources') or marker['file_sources']!=customer_file_sources(messages)):return False
    if marker.get('sources'):
        return marker.get('quantity_message_id')==m['message_id'] and marker['sources']==source_proof(messages)
    return len(messages)==1 and fingerprint(m)==marker['source_digest']


def try_prepare(intake,run,payload,messages,*,batch=False):
    if payload.get('submitted_payload') or payload.get('request_id'):return False
    if uncovered_quantities(messages):return False
    quantities=[m for m in messages if explicit_quantity(m)]
    if not quantities or (not batch and len(quantities)!=1):return False
    m=quantities[0];quantity=explicit_quantity(m)
    if not quantity:return False
    if not all(intake.accepts(item) for item in quantities) or not intake.quiet_now(run,payload):return False
    from hub.color_quantity import pending_media
    if any(explicit_quantity(item).get('model_name') for item in quantities) and any(pending_media(x) for x in messages):
        intake.state(run['id'],'review',{'reason':'Đã rõ mẫu và tổng '+quantity['quantity']+' cái; ảnh đính kèm chưa tải được, cần lấy đủ ảnh trước khi tạo đơn.','proposed_orders':quantity_lines(quantity,run['id'],[])})
        return True
    from hub.intake_lifecycle import reusable
    from hub.evidence_document import select_sources
    with intake.store.db() as db:
        sources=select_sources(db,run['account'],run['thread_id'],[x['message_id'] for x in messages])
        source=next(x for x in sources if x['message_id']==m['message_id'])
        if any(not reusable(db,{'payload':json.dumps(x),'source_result':'{}'}) for x in messages):return False
        from hub.previous_image_batch import select as previous_images
        previous=previous_images(db,run,payload,sources)
        current_sources=sources
        if previous:
            sources=sorted(previous['sources']+sources,key=lambda x:(x['timestamp'],x['message_id']))
    has_batch_customer_image = any(
        s.get('origin') == 'customer'
        and not s.get('revision')
        and not s.get('recalled')
        and not s.get('quoted_image')
        and s.get('images')
        for s in sources
    )
    if any(
        x.get('quoted_image')
        and not x.get('images')
        and not (x['quoted_image'].get('resolved') or has_batch_customer_image)
        for x in sources
    ):
        intake.state(run['id'],'review',{'reason':'Số lượng đã rõ; cần chụp đúng đoạn chat Zalo có ảnh trích dẫn làm bằng chứng trước khi lên đơn.','quote_screenshot_required':True})
        return True
    binding=intake.resolve_customer_binding(run,payload['group_name'])
    if not binding:return False
    if quantity.get('sample_default') and not any(x.get('images') or x.get('assets') for x in sources):
        intake.state(run['id'],'review',{'reason':'Yêu cầu lên mẫu 2 cái cần nguồn mẫu tương ứng'})
        return True
    photos=customer_image_sources(sources) if quantity.get('per_image') else []
    if quantity.get('per_image') and not 1<=len(photos)<=30:
        intake.state(run['id'],'review',{'reason':'Mỗi mẫu đã có số lượng; cần 1–30 ảnh khách gửi đã tải đủ, không tính ảnh nhân viên.'})
        return True
    files=customer_file_sources(sources) if quantity.get('per_file') else []
    if quantity.get('per_file') and not 1<=len(files)<=30:
        intake.state(run['id'],'review',{'reason':'Mỗi file đã có số lượng; cần 1–30 file khách gửi.'})
        return True
    # Only check whether THIS incoming message was already processed, not an old order/model.
    for item in quantities:
        existing=intake.engine.erp.match_order(binding['customer_id'],item['message_id'])
        if existing.get('truncated') or existing.get('matches'):
            intake.state(run['id'],'review',{'reason':'Tin đặt này đã có tham chiếu ERP; không tạo trùng'})
            return True
    payload['messages']=[x['message_id'] for x in sources]
    if previous:
        payload['previous_image_batch']={k:v for k,v in previous.items() if k!='sources'}
    extra_notes=''
    if not batch:
        expired_quotes = [str(x['quoted_image'].get('message_id') or '') for x in sources if x.get('quoted_image') and x['quoted_image'].get('resolved') and not x.get('images')]
        expired_quotes = [q for q in expired_quotes if q]
        if quantity.get('line_note') or expired_quotes:
            note_parts = []
            if expired_quotes:
                note_parts.append('Đặt lại theo mẫu trích dẫn cũ (ID ảnh gốc: ' + ', '.join(expired_quotes) + '); đối chiếu mẫu có sẵn.')
            notes=[x.get('text','').strip() for x in sources if x['message_id']!=m['message_id'] and x.get('origin')=='customer' and not x.get('recalled') and not x.get('revision') and x.get('text','').strip() and not x.get('text','').strip().startswith('[')]
            note_parts.extend(notes)
            extra_notes='\n'.join(note_parts)
    marker={'source_digest':fingerprint(source),'quantity_message_id':m['message_id'],'sources':source_proof(sources),**quantity,**({'image_sources':photos} if quantity.get('per_image') else {}),**({'file_sources':files} if quantity.get('per_file') else {})}
    if extra_notes:
        marker['extra_notes']=extra_notes
    payload.update(customer_binding=binding,request_id='chatwoot-id:'+run['id'],
        text_quantity_order=marker,image_groups_verified=True,
        orders=quantity_lines(quantity,run['id'],photos,extra_notes=extra_notes,files=files,thread_id=run['thread_id']))
    if batch:
        items=[{'message_id':item['message_id'], 'details':explicit_quantity(item)} for item in quantities]
        payload['text_quantity_order']={'batch_items':items,'sources':source_proof(sources)}
        payload['orders']=[quantity_lines(item['details'],run['id'],[])[0] for item in items]
        grouped=quantity_groups(sources)
        for index,(group,line) in enumerate(zip(grouped,payload['orders']),1):
            media_ids=[x['message_id'] for x in group if x.get('images') or x.get('assets') or x.get('attachments')]
            line['ten_mau']=('Lên mẫu' if items[index-1]['details'].get('sample_default') else 'Mẫu theo ảnh khách')+' '+str(index)
            line['ghi_chu_mau_do']=(line.get('ghi_chu_mau_do','')+'\nNguồn mẫu: '+', '.join(media_ids)).strip()
    with intake.store.db() as db:
        if previous:
            db.execute('BEGIN IMMEDIATE')
            checked=previous_images(db,run,payload,current_sources)
            if not checked or checked['run_id']!=previous['run_id'] or source_proof(checked['sources'])!=source_proof(previous['sources']):
                return False
        changed=db.execute("UPDATE intake_runs SET state='awaiting_evidence',payload=?,result=? WHERE id=? AND state IN ('review','analyzing','waiting_details') AND json_extract(payload,'$.request_id') IS NULL AND json_extract(payload,'$.submitted_payload') IS NULL",
          (json.dumps(payload,ensure_ascii=False),json.dumps({'reason':'Số lượng rõ trong tin chữ; lên đơn mới, không nhận diện ảnh/xác minh mẫu bằng AI'},ensure_ascii=False),run['id'])).rowcount
    return bool(changed)


def split_explicit(intake,run,payload,messages):
    if len(messages)<2 or payload.get('request_id') or payload.get('submitted_payload'):return False
    uncovered=uncovered_quantities(messages)
    if uncovered:
        from hub.text_quantity_policy import total_quantity_request
        if total_quantity_request(messages):return False
        from hub.intake_semantic_fallback import defer
        return defer(payload, 'uncovered_quantity_messages')
    groups=quantity_groups(messages)
    selected=[m for m in messages if explicit_quantity(m)]
    if any(explicit_quantity(m).get('per_image') or explicit_quantity(m).get('per_file') for m in selected):
        if len(selected)==1:return False
        from hub.intake_semantic_fallback import defer
        return defer(payload, 'per_sample_mixed_quantities')
    # Several explicit requests in one collection window are independent orders.
    if len(selected)<2:return False
    covered=[m['message_id'] for g in groups for m in g if explicit_quantity(m)]
    if len(groups)!=len(selected) or sorted(covered)!=sorted(m['message_id'] for m in selected):
        from hub.intake_semantic_fallback import defer
        return defer(payload, 'ambiguous_quantity_groups')
    from hub.color_quantity import parse as color_parse
    if (
        all(isinstance(color_parse(m), dict) and not color_parse(m).get('invalid') for m in selected)
        or all(explicit_quantity(m).get('meter_lot') for m in selected)
    ):
        import hashlib, time
        results = []
        for context in groups:
            m = next(x for x in context if explicit_quantity(x))
            identity = hashlib.sha256(('text-quantity:' + run['account'] + ':' + run['thread_id'] + ':' + m['message_id']).encode()).hexdigest()
            cp = {k: v for k, v in payload.items() if k in ('group_name', 'sender', 'sender_key', 'collection_scope', 'unified_intake', 'manual_quiet_until')}
            cp.update(
                messages=[x['message_id'] for x in context],
                first_timestamp=min(x['timestamp'] for x in context),
                last_timestamp=max(float(payload.get('last_timestamp', 0)), max(x['timestamp'] for x in context)),
                model_parent=run['id'],
            )
            with intake.store.db() as db:
                db.execute(
                    "INSERT OR IGNORE INTO intake_runs(id,account,thread_id,conversation,state,payload,created) VALUES(?,?,?,?,'analyzing',?,?)",
                    (identity, run['account'], run['thread_id'], run['conversation'], json.dumps(cp, ensure_ascii=False), time.time()),
                )
                child = dict(db.execute('SELECT * FROM intake_runs WHERE id=?', (identity,)).fetchone())
            if child['state'] in ('analyzing', 'review', 'waiting_details'):
                try:
                    prepared_child = try_prepare(intake, child, json.loads(child['payload']), context)
                    if not prepared_child:
                        with intake.store.db() as db:
                            st_now = db.execute('SELECT state FROM intake_runs WHERE id=?', (identity,)).fetchone()[0]
                        if st_now == 'analyzing':
                            intake.state(identity, 'review', {'reason': 'Chưa đủ điều kiện tạo đơn độc lập cho mẫu phân màu này.'})
                except Exception as exc:
                    intake.state(identity, 'review', {'reason': type(exc).__name__})
            with intake.store.db() as db:
                child_state = db.execute('SELECT state FROM intake_runs WHERE id=?', (identity,)).fetchone()[0]
            results.append({'run_id': identity, 'message_id': m['message_id'], 'state': child_state})
        intake.state(run['id'], 'superseded', {'reason': 'Các yêu cầu phân màu/lô được tách thành đơn độc lập theo từng mẫu', 'quantity_orders': results})
        return True
    prepared=try_prepare(intake,run,payload,messages,batch=True)
    if not prepared:
        intake.state(run['id'],'review',{'reason':'Chưa đủ điều kiện chuẩn bị tất cả dòng sản phẩm trong cùng đơn.'})
    return True
