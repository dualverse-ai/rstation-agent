import sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0,str(Path(__file__).resolve().parents[1] / 'src'))
import common, recovery, monitor

def test_current_budget_updates_without_replacing_controller(tmp_path,monkeypatch):
 workers=[{'name':'codex_2'},{'name':'claude_1'}]
 for w in workers:(tmp_path/w['name']).mkdir()
 cached={'storage_gb':10,'workers':workers}
 manager=SimpleNamespace(run=tmp_path,config=cached,last_storage=0,states={w['name']:{'token':'unchanged'} for w in workers},persist=lambda _:None,log=lambda *_:None)
 monkeypatch.setattr(recovery,'workspace_bytes',lambda _:12_000_000_000)
 common.save(tmp_path/'run.json',{'storage_gb':50,'workers':[{'name':'codex_2','storage_gb':117},{'name':'claude_1'}]})
 recovery.ResearchManager.check_storage(manager)
 assert '117 GB advisory' in (tmp_path/'codex_2/STORAGE_USAGE.txt').read_text()
 assert '50 GB advisory' in (tmp_path/'claude_1/STORAGE_USAGE.txt').read_text()
 assert all(s['token']=='unchanged' for s in manager.states.values())
 assert cached['storage_gb']==10
 common.save(tmp_path/'run.json',{'storage_gb':60,'workers':[{'name':'codex_2','storage_gb':150},{'name':'claude_1'}]})
 manager.last_storage=0;recovery.ResearchManager.check_storage(manager)
 assert '150 GB advisory' in (tmp_path/'codex_2/STORAGE_USAGE.txt').read_text()
 assert '60 GB advisory' in (tmp_path/'claude_1/STORAGE_USAGE.txt').read_text()

def test_warning_uses_worker_allowance(tmp_path,monkeypatch):
 w={'name':'gemini_1','storage_gb':150};(tmp_path/w['name']).mkdir()
 c={'storage_gb':50,'workers':[w]};common.save(tmp_path/'run.json',c)
 logs=[];manager=SimpleNamespace(run=tmp_path,config=c,last_storage=0,states={w['name']:{}},persist=lambda _:None,log=lambda *v:logs.append(v))
 monkeypatch.setattr(recovery,'workspace_bytes',lambda _:100_000_000_000)
 recovery.ResearchManager.check_storage(manager)
 assert not logs
 monkeypatch.setattr(recovery,'workspace_bytes',lambda _:140_000_000_000)
 manager.last_storage=0;recovery.ResearchManager.check_storage(manager)
 assert len(logs)==1 and '150 GB' in logs[0][1]

def test_instructions_and_status_use_same_worker_allowance(tmp_path,monkeypatch):
 from main import parser,build_config
 c=build_config(parser().parse_args(['start','test_problem','--name','storage_test']),{'category':'closed_ended'})
 c['workers'][0]['storage_gb']=117;c['workers'][1]['storage_gb']=150
 for w,expected in zip(c['workers'],[117,150,50]):
  text=common.researcher_instructions(c,w,tmp_path/w['name'])
  assert f'within {expected} GB' in text
 common.save(tmp_path/'run.json',c)
 rows=monitor.snapshot(tmp_path)['workers']
 assert [r['storage_budget_gb'] for r in rows]==[117,150,50]

def test_legacy_runwide_allowance_preserved():
 c={'storage_gb':175,'workers':[{'name':'gemini_1'}]}
 assert common.storage_budget(c,c['workers'][0])==175
