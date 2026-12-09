"""Neon defaults must not remove legacy model/context selections."""
import json,sys
from pathlib import Path
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1] / 'src'))
from main import parser,build_config
from antigravity import prepare_profile
from council import MODELS

def test_new_worker_defaults_to_neon():
 args=parser().parse_args(['start','test','--codex','0','--claude','0','--gemini','1'])
 c=build_config(args,{'category':'open_ended'})
 assert c['workers'][0]['model']=='gemini-4-neon-xhigh'
 assert c['gemini_context_tokens']==500000

def test_explicit_legacy_model_and_budget_remain_valid():
 args=parser().parse_args(['start','test','--codex','0','--claude','0','--gemini','1','--gemini-model','gemini-4-argon','--gemini-context-tokens','300000'])
 c=build_config(args,{'category':'open_ended'})
 assert c['workers'][0]['model']=='gemini-4-argon'
 assert c['gemini_context_tokens']==300000

def test_new_runs_enforce_context_floor():
 with pytest.raises(SystemExit):
  parser().parse_args(['start','test','--gemini-context-tokens','299999'])

def test_explicit_council_order_is_kept(tmp_path):
 from common import save
 from council import Store
 store=Store(tmp_path)
 choices=['gemini-4-carbon','gemini-api://gemini-4-neon']
 save(store.root/'policy.json',{'models':{'gemini':choices}})
 assert store.policy()['models']['gemini']==choices

def test_new_custom_selector_is_neon_500k(tmp_path):
 prepare_profile(tmp_path)
 p=tmp_path/'.home/.gemini/antigravity-cli/settings.json'
 models=json.loads(p.read_text())['customModelsConfig']['customModels']
 assert models['gemini-4-neon-xhigh']=={'modelName':'gemini-4-neon-xhigh','maxTokens':500000}

def test_explicit_run_budget_is_preserved_for_carbon(tmp_path):
 prepare_profile(tmp_path,model_name='gemini-4-carbon',context_tokens=300000)
 models=json.loads((tmp_path/'.home/.gemini/antigravity-cli/settings.json').read_text())['customModelsConfig']['customModels']
 assert models['gemini-api://gemini-4-carbon']['maxTokens']==300000

def test_council_uses_neon_first_but_keeps_saved_argon_eligible():
 assert MODELS['gemini'][0]=='gemini-4-neon-xhigh'
 assert 'gemini-4-argon' in MODELS['gemini']


def test_empty_native_model_uses_neon_fallback(tmp_path):
 from antigravity import AntigravityResume
 launch=AntigravityResume().prepare_launch(executable='agy',run_dir=str(tmp_path),model_name='',prompt='test')
 assert launch.command[launch.command.index('--model')+1]=='gemini-4-neon-xhigh'

def test_saved_carbon_council_policy_uses_neon_for_new_advisers(tmp_path):
 from common import save
 from council import Store
 store=Store(tmp_path)
 save(store.root/'policy.json',{'models':{'gemini':['gemini-4-carbon','gemini-4-argon']}})
 assert store.policy()['models']['gemini']==['gemini-4-neon-xhigh','gemini-4-neon','gemini-4-carbon','gemini-4-argon']

def test_saved_neon_adviser_remains_eligible(tmp_path):
 from common import save
 from council import Store
 store=Store(tmp_path)
 save(tmp_path/'run.json',{'workers':[{'name':'codex_1','kind':'codex'}]})
 legacy=['gemini-4-neon','gemini-4-carbon','gemini-4-argon']
 save(store.root/'policy.json',{'enabled':['codex_1'],'max_pending':12,'models':{'gemini':['gemini-4-neon']}})
 store.submit('codex_1','saved','First question',family='gemini')
 save(store.root/'policy.json',{'enabled':['codex_1'],'max_pending':12,'models':{'gemini':legacy}})
 store.submit('codex_1','saved','Follow-up')
 store.submit('codex_1','new','New question',family='gemini')
 sessions=store.snapshot()['sessions']
 assert sessions['codex_1:saved']['model']=='gemini-4-neon'
 assert sessions['codex_1:new']['model']=='gemini-4-neon-xhigh'
