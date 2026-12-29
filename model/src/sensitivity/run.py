import sys,json,os,hashlib
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(ROOT),str(ROOT/'src')]
from src.sensitivity.schema import SensitivityRequest
from src.sensitivity.engine import Analysis,write_reports,load_standard_data
from src.sensitivity.joint import JointAnalysis,write_joint_reports
from src.sensitivity.combined_report import build_combined_report

def emit(**kw):print('[PROGRESS] '+json.dumps(kw,ensure_ascii=False),flush=True)
if __name__=='__main__':
    req=SensitivityRequest.model_validate(json.loads(Path(sys.argv[1]).read_text()))
    out=Path(sys.argv[2]);base=Path(os.environ['DATA_DIR']).resolve();data=(base/req.dataset).resolve()
    data.relative_to(base)
    os.environ['LP_SOLVER']='highs'
    if req.pv.mech_to_storage or req.compare_mechanism_modes:
        emit(stage='slow_mode',timeout_hint_s=7200,reason='按容量和机制电价重新求解调度')
    joint=bool(req.capacities_mwh or req.compare_mechanism_modes)
    cls=JointAnalysis if joint else Analysis
    a=cls(req,load_standard_data(str(data)),emit)
    result=a.run();result['dataset_sha256']=hashlib.sha256(data.read_bytes()).hexdigest()
    (write_joint_reports if joint else write_reports)(a,result,out)
    emit(stage='report',message='Building integrated report with sensitivity analysis')
    build_combined_report(a,result,out)
    emit(stage='done',result_json='result.json',files=result['files'])
