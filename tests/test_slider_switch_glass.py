import unittest,pathlib
H=pathlib.Path('public/index.html').read_text()
class SliderSwitchGlassTests(unittest.TestCase):
 def test_scoped(self):
  self.assertIn('Project slider + switch only',H)
  self.assertIn('.switch-row input[type="checkbox"]:checked{background:linear-gradient(180deg,#3ddc68',H)
  self.assertIn('.nav-item.active,.exam-pane-item.active{color:#3b9dff}',H)
 def test_no_sitewide_duskyr(self):
  self.assertNotIn('duskyr',H.lower())
if __name__=='__main__': unittest.main()
