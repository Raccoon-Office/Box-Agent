"""A terminal recovery must not request another designer after failed QA."""
import json
import os
import subprocess

import pytest

from tests.test_pptx_design_plan import SKILL, NODE, design_case, record_response, run
from tests.test_pptx_design_recovery import decision, fresh


@pytest.mark.parametrize("matches_deck", [True, False])
@pytest.mark.parametrize("child_exit", [0, 1])
def test_terminal_fallback_stays_partial_without_reopening_design(
    design_case, matches_deck, child_exit,
):
    root, outline, _, _ = design_case
    fresh(root, outline)
    record_response(root, decision(4))
    assert run("design_plan.js", "accept", "design_input.json", cwd=root).returncode != 0
    record_response(root, {"theme_id": "not-registered", "slides": [{}] * 4})
    accepted = run("design_plan.js", "accept", "design_input.json", cwd=root)
    assert accepted.returncode == 0, accepted.stderr
    delivery = json.loads(accepted.stdout)
    deck_path = delivery["deck"]
    if not matches_deck:
        delivery["deck"] = str(root / "different-recovery.deck.json")
        (root / "qa/design_delivery.json").write_text(json.dumps(delivery))
    preload = root / "failed-qa.cjs"
    preload.write_text(r'''
const cp=require('child_process'),fs=require('fs'),path=require('path'),original=cp.spawnSync;
cp.spawnSync=function(command,args,options){
 if(args[0].endsWith('validate_deck_spec.js')){
  const report=args[args.indexOf('--report')+1];fs.mkdirSync(path.dirname(report),{recursive:true});
  fs.writeFileSync(report,JSON.stringify({ok:true,issues:[],warnings:[]}));
  return {status:0,stdout:'',stderr:''};
 }
 if(args[0].endsWith('render_deck_html.js')){
  fs.writeFileSync(args[args.indexOf('--out')+1],'<html>retained draft</html>');
  return {status:0,stdout:'',stderr:''};
 }
 if(args[0].endsWith('html_self_check.js')){
  const report=args[args.indexOf('--report')+1];fs.mkdirSync(path.dirname(report),{recursive:true});
  fs.writeFileSync(report,JSON.stringify({ok:false,issues:['slide-01 div.cards-grid: visible content extends outside the slide bounds.'],warnings:[]}));
  return {status:Number(process.env.PPT_TEST_QA_EXIT),stdout:'',stderr:'overflow'};
 }
 return original.call(this,command,args,options);
};
''')
    output = root / "final.html"
    result = subprocess.run(
        [NODE, str(SKILL / "scripts/finalize_controlled_deck.js"), deck_path,
         "--out", str(output), "--require-pptx"],
        cwd=root, env={**os.environ, "NODE_OPTIONS": f"--require={preload}",
                      "PPT_TEST_QA_EXIT": str(child_exit)}, capture_output=True, text=True,
    )
    assert result.returncode != 0, result.stdout + result.stderr
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert report["stage"] == "html_self_check" and report["delivery_status"] == "partial"
    assert report["render_quality"]["ok"] is False
    assert report["correction_required"] is (not matches_deck)
    assert report["ok"] is False and report["blocking"] is True
    assert report["pptx"] is None and output.exists()
    assert json.loads((root / "qa/finalization.json").read_text()) == report
