"""Primary-sender slips: one image per independent, idempotent ERP task."""
import hashlib,json,time

def run(intake,parent,messages):
 policy=intake.policy(parent['account']) or {}
 from hub.canavi_slip_policy import selected as select_slips
 selected=[m for m in select_slips(policy,parent,messages) if intake.accepts(m)]
 if not selected:return False
 if sum(len(m["images"]) for m in selected)>30:
  intake.state(parent["id"],"review",{"reason":"Cụm vượt 30 ảnh; cần tách cụm"});return True
 from hub.production_slips import classify
 from hub.intake_lifecycle import reusable
 results=[]
 selected_ids={x['message_id'] for x in selected}
 with intake.store.db() as db:
  db.execute('CREATE TABLE IF NOT EXISTS individual_slip_tasks(id TEXT PRIMARY KEY,parent_id TEXT,message_id TEXT,state TEXT,result TEXT,created REAL)')
  payload=json.loads(db.execute('SELECT payload FROM intake_runs WHERE id=?',(parent['id'],)).fetchone()[0])
 for m in selected:
  identity=hashlib.sha256(json.dumps(['individual-slip-v1',parent['account'],parent['thread_id'],m['message_id'],m.get('revision',0)]).encode()).hexdigest()
  with intake.store.db() as db:
   old=db.execute('SELECT state,result FROM individual_slip_tasks WHERE id=?',(identity,)).fetchone()
   if old:
    results.append({'run_id':identity,'message_id':m['message_id'],'state':old['state']});continue
   quoted=m.get('quoted_image')
   qid=str(quoted.get('message_id') or '').strip() if isinstance(quoted,dict) else ''
   if qid and (
    qid in selected_ids
    or not reusable(db,{'payload':json.dumps({**m,'message_id':qid}),'source_result':'{}'})
    or db.execute("SELECT 1 FROM individual_slip_tasks t JOIN intake_runs r ON r.id=t.parent_id WHERE r.account=? AND r.thread_id=? AND t.message_id=? AND t.state!='not_slip'",(parent['account'],parent['thread_id'],qid)).fetchone()
   ):
    results.append({'message_id':m['message_id'],'state':'quoted_slip_reference','quoted_message_id':qid});continue
   if not reusable(db,{'payload':json.dumps(m),'source_result':'{}'}):
    results.append({'message_id':m['message_id'],'state':'source_consumed'});continue
   db.execute("INSERT INTO individual_slip_tasks VALUES(?,?,?,'classifying','{}',?)",(identity,parent['id'],m['message_id'],time.time()))
  try:
   images=intake.store.images(m['images'])
   if len(images)!=1:raise ValueError('Một tin chứa nhiều ảnh; cần tách nguồn trước khi lập phiếu')
   verdict=classify(intake.engine.settings,images[0],store=intake.store)
   if not verdict['accepted']:
    state='not_slip';detail=verdict
   else:
    cp={k:payload[k] for k in ('group_name','sender','sender_key','collection_scope','last_timestamp') if k in payload}
    cp.update(messages=[m['message_id']],first_timestamp=m['timestamp'],unified_intake=True,model_parent=parent['id'],individual_slip=True,individual_slip_rules=2)
    with intake.store.db() as db:
     db.execute("INSERT OR IGNORE INTO intake_runs(id,account,thread_id,conversation,state,payload,created) VALUES(?,?,?,?,'analyzing',?,?)",(identity,parent['account'],parent['thread_id'],parent['conversation'],json.dumps(cp,ensure_ascii=False),time.time()))
    child=dict(parent,id=identity)
    # Only this slip is supplied to the order agent; no maket/file prerequisite.
    from hub.slip_reader import enabled as slip_reader_enabled, run_erp_slip
    if slip_reader_enabled(intake.engine.settings.database):
     run_erp_slip(intake,child,m)
    else:
     intake.agent_loop.run(child,[m],staff_images_checked=True)
    with intake.store.db() as db:
     r=db.execute('SELECT state,result FROM intake_runs WHERE id=?',(identity,)).fetchone()
    detail=json.loads(r['result']);state=r['state']
  except Exception as exc:
   from hub.intake_errors import detail as error_detail
   state='review';detail={'reason':error_detail(exc)}
  with intake.store.db() as db:
   db.execute('UPDATE individual_slip_tasks SET state=?,result=? WHERE id=?',(state,json.dumps(detail,ensure_ascii=False),identity))
  results.append({'run_id':identity,'message_id':m['message_id'],'state':state,'result':detail})
 # Non-slip images do not consume the conversation. Continue with the remaining
 # quantity/conversation route; print approvals have their own durable queue.
 # Keep cached results so a reply to a sample is not read again on retry.
 if results and all(r['state'] in ('not_slip','quoted_slip_reference') for r in results):return False
 settled_states={'not_slip','quoted_slip_reference','source_consumed','superseded','created','awaiting_evidence','evidence_ready'}
 parent_state='superseded' if (results and all(r['state'] in settled_states for r in results)) else 'review'
 intake.state(parent['id'],parent_state,{'reason':'Đã tách từng ảnh: phiếu lên ERP độc lập; maket giữ cho luồng file','individual_slips':results})
 return True
