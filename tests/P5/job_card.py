"""Run the Vue job card and event reducer in Chromium with a controlled API."""

from pathlib import Path
from subprocess import check_output

from playwright.sync_api import expect, sync_playwright

WEB = Path(__file__).resolve().parents[2] / "web"

# Build in memory without starting the application or touching web/dist.
BUILD = """
import {build} from 'vite'
import vue from '@vitejs/plugin-vue'
const entry = process.cwd().replaceAll('\\\\', '/') + '/job-test.js'
const result = await build({
  configFile: false, envFile: false, logLevel: 'error',
  plugins: [vue(), {
    name: 'job-test',
    resolveId(id) { if (id === entry) return id },
    load(id) { if (id === entry) return process.argv[1] },
  }],
  build: {write:false, rollupOptions:{input:entry, output:{format:'iife'}}},
})
process.stdout.write(result.output.find(x => x.isEntry).code)
"""

APP = """
import {createApp, h, nextTick, ref} from 'vue'
import JobCard from './src/job-card/JobCard.vue'
import {applyEvent} from './src/task/stream.js'

const task = ref({root_id:'1', cursor:'1', state:'active', activity:[],
  task:{task_id:'1', attempt_no:1, state:'running'}})
window.calls = []
window.pending = []
window.data = {jobs:[], receipts:[]}
async function request(path) {
  calls.push(path)
  const response = structuredClone(data)
  if (window.hold) await new Promise(resolve => pending.push(resolve))
  return response
}
createApp({render: () => h(JobCard, {
  root:'1', request, snapshot:task.value, final:task.value.state==='done',
})}).mount('#app')
window.advance = async (kind, n=1) => {
  for (let i=0; i<n; i++) {
    const previous = task.value.cursor
    const event = {kind, v:1, root_id:'1', task_id:'1', attempt_no:1, previous,
      event_id:String(+previous+1), step_no:1, delta:kind==='tool.finished'?undefined:'a'}
    if (kind==='done') task.value = {...task.value, state:'done'}
    else if (applyEvent(task.value, event)!=='applied') throw Error('unexpected reload')
    await nextTick()
  }
}
"""


def exercise(page):
    bundle = check_output(["node", "--input-type=module", "-e", BUILD, APP], cwd=WEB)
    page.clock.install()
    page.set_content('<div id="app"></div>')
    page.add_script_tag(content=bundle.decode())
    page.evaluate("advance('expert.delta', 62)")
    page.evaluate("advance('expert.reasoning', 20)")
    pair = ["jobs?root_id=1", "jobs/receipts?root_id=1"]
    assert page.evaluate("calls") == pair
    page.evaluate("window.hold=true; advance('tool.finished', 4)")
    assert page.evaluate("calls") == pair * 2
    page.evaluate("""
        data.jobs=[{job_id:'1',operation_id:'10',task_id:'1',state:'running',can_stop:true}]
        data.receipts=[{receipt_id:'1',task_id:'1',ref:{tool:'sample'}}]
        window.hold=false
        pending.forEach(resolve=>resolve())
    """)
    expect(page.get_by_text("运行中", exact=True)).to_be_visible()
    expect(page.get_by_text("工具回执已保存")).to_be_visible()
    assert page.evaluate("calls") == pair * 3
    page.evaluate("data.jobs[0].state='succeeded'; data.jobs[0].can_stop=false")
    page.clock.fast_forward(4001)
    expect(page.get_by_text("已就绪", exact=True)).to_be_visible()
    page.clock.fast_forward(8000)
    assert page.evaluate("calls") == pair * 4
    page.get_by_role("button", name="刷新作业").click()
    page.evaluate("advance('done')")
    expect(page.get_by_text("作业核对清单")).to_be_visible()
    assert page.evaluate("calls") == pair * 6


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        exercise(browser.new_page())
        browser.close()
