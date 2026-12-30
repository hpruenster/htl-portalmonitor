import os
import unittest
from playwright.sync_api import sync_playwright
from monitor import build_report, full_list, search, browser_options, options, choose

class DiffTests(unittest.TestCase):
    def test_baseline_survives_failure(self):
        old = {"last_verified":{"Wien":[{"id":"a"}]}}
        report=build_report([{"state":"Wien","status":"error","jobs":[]}],old)
        self.assertFalse(report["complete"])
        self.assertEqual(report["last_verified"],old["last_verified"])
        self.assertEqual(report["changes"],[])
    def test_verified_zero(self):
        old={"last_verified":{"Wien":[{"id":"a"}]}}
        report=build_report([{"state":"Wien","status":"verified","jobs":[]}],old)
        self.assertEqual(report["changes"][0]["type"],"no_longer_listed")
        self.assertTrue(report["complete"])
    def test_new(self):
        report=build_report([{"state":"Wien","status":"verified","jobs":[{"id":"b"}]}],{})
        self.assertEqual(report["changes"][0]["type"],"new_or_changed")

class BrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw=sync_playwright().start()
        cls.browser=cls.pw.chromium.launch(**browser_options())
    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
    def setUp(self):
        self.page=self.browser.new_page()
    def tearDown(self):
        self.page.close()
    def test_dropdown(self):
        self.page.set_content("""
          <ng-select id="filterTenantId"><span class="ng-value-label"></span>
          <input role="combobox" onclick="document.querySelector('ng-dropdown-panel').hidden=false">
          </ng-select>
          <ng-dropdown-panel hidden><div class="ng-option" role="option"
          onclick="document.querySelector('.ng-value-label').textContent=this.textContent;this.parentNode.hidden=true">Wien</div>
          <div class="ng-option" role="option">Burgenland</div></ng-dropdown-panel>
        """)
        c,p,opts=options(self.page,"filterTenantId")
        self.assertEqual(opts,["Wien","Burgenland"])
        choose(c,p,"Wien")
    def test_new_search_replaces_stale_count(self):
        self.page.set_content("""
          <div class="announcement-list-result-count">14 Suchtreffer</div>
          <button onclick="document.querySelector('.announcement-list-result-count').remove();
          setTimeout(()=>document.body.insertAdjacentHTML('beforeend','<div class=announcement-list-result-count>0 Suchtreffer</div>'),250)">Suchen</button>
        """)
        self.assertEqual(search(self.page),0)
    def test_lazy_load(self):
        self.page.set_content("""
          <div class="announcement-list-result-items" style="height:100px;overflow:auto">
          <div class="card announcement"><div class="card-header">AHS/BMHS</div><div class="card-block"></div></div></div>
          <script>
          const sc=document.querySelector('.announcement-list-result-items');
          const block=document.querySelector('.card-block');
          function add(n){block.insertAdjacentHTML('beforeend', '<div class="job-item" style="height:160px"><div class="job-item-content"><div class="job-item-content-header">Bautechnik '+n+'</div><a href="https://example.com">HTL '+n+'</a></div></div>')}
          add(1);
          sc.addEventListener('scroll',()=>{if(block.children.length<3)add(block.children.length+1)});
          </script>
        """)
        self.assertEqual(len(full_list(self.page,3)),3)
        self.assertEqual(full_list(self.page,0),[])
    def test_count_mismatch_fails(self):
        self.page.set_content("""
          <div class="announcement-list-result-items" style="height:100px">
          <div class="card announcement"><div class="card-header">AHS/BMHS</div>
          <div class="job-item"><div class="job-item-content"><div class="job-item-content-header">Bautechnik</div><a href="https://example.com">HTL</a></div></div></div></div>
        """)
        with self.assertRaisesRegex(RuntimeError,"unvollständig"):
            full_list(self.page,2)

if __name__=="__main__":
    unittest.main()
