"""A failed optional preview lookup must not turn an exported PPTX into a failure."""
import json
import os
import subprocess
import pytest

from tests.test_pptx_html_export import FINALIZE_SCRIPT_PATH, NODE
from tests.test_pptx_design_regressions import render_case
from tests.pptx_test_support import skip_unavailable_pptx_runtime


def test_preview_metadata_failure_keeps_successful_pptx_delivery(tmp_path):
    if NODE is None:
        pytest.skip('Node.js is required for HTML/PPTX export tests')
    deck_path, _ = render_case(tmp_path, ['cards-grid-v1'])
    preload = tmp_path / 'preview-permission.cjs'
    preload.write_text('''const fs=require('fs'),stat=fs.statSync,path=require('path');
fs.statSync=function(file,...args){
 if(process.argv[1]?.endsWith('finalize_controlled_deck.js')
  && String(file).includes('export-previews') && path.basename(String(file))==='slide-01.png'){
   throw Object.assign(new Error('optional preview unreadable'),{code:'EACCES'});
 }
 return stat.call(this,file,...args);
};''')
    html = tmp_path / 'index.html'
    result = subprocess.run([NODE, str(FINALIZE_SCRIPT_PATH), str(deck_path), '--out', str(html),
                             '--require-pptx'], capture_output=True, text=True,
                            env={**os.environ, 'NODE_OPTIONS': f'--require={preload}'})
    skip_unavailable_pptx_runtime(result)
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert report['ok'] and report['delivery_status'] == 'complete'
    assert html.with_suffix('.pptx').is_file()
    assert report['source_previews'] == [] and report['preview_source'] is None
