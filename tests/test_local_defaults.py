"""User-local configuration against disposable installations."""
from contextlib import chdir, redirect_stdout, redirect_stderr
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from docsrc.cli import main
from docsrc.core import defaults
from docsrc.core.installation import initialize


class LocalDefaultsTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp).resolve()
        self.enterContext(patch.dict(os.environ, HOME=tmp, XDG_STATE_HOME=tmp, XDG_CONFIG_HOME=tmp+"/config"))
        os.environ.pop("DOCSRC_INSTALLATION",None)
        self.state = self.root/"custom state"
        self.library = self.root/"notes"

    def cli(self,*args,fail=False):
        out,err = io.StringIO(),io.StringIO()
        with redirect_stdout(out),redirect_stderr(err):
            status=main(list(map(str,args)))
        self.assertEqual(status,int(fail),err.getvalue())
        return err.getvalue() if fail else json.loads(out.getvalue())

    def test_first_init_existing_selection_and_cleanup(self):
        info=self.cli("--installation",self.state,"init","--library",self.library)
        self.assertEqual(self.cli("config","defaults")["defaults"]["installation_id"],info["installation_id"])
        self.assertEqual(defaults.read()["collection"],"reference")
        self.assertEqual(defaults.path(),self.root/"config/docsrc/config.json")
        self.assertEqual(defaults.path().stat().st_mode & 0o777,0o600)
        self.assertEqual(self.cli("collections","list")["items"],["reference"])
        second=self.root/"second"
        self.cli("--installation",second,"--collection","different","init","--library",self.root/"second-library")
        self.assertEqual(self.cli("collections","list")["items"],["reference"])
        with patch.dict(os.environ,DOCSRC_INSTALLATION=str(second)):
            self.assertEqual(self.cli("collections","list")["items"],["reference"])
            self.assertEqual(self.cli("--installation",self.state,"collections","list")["items"],["reference"])
        script=Path(__file__).resolve().parents[1]/"tools/clean_x_notices.py"
        result=subprocess.run([sys.executable,str(script),"--all-collections","--dry-run"],
                              capture_output=True,text=True,timeout=15,env=dict(os.environ,DOCSRC_INSTALLATION=str(second)))
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn(str(self.state),result.stdout)
        self.assertIn("Total: 0 matching",result.stdout)

    def test_existing_multicollection_selection_and_precedence(self):
        initialize(self.state,self.library)
        self.cli("--installation",self.state,"collections","create","finance-id")
        self.cli("--installation",self.state,"--collection","finance-id","collections","rename","Finance")
        self.cli("--installation",self.state,"--collection","finance","config","use")
        self.assertEqual(defaults.read()["collection"],"finance-id")
        self.cli("--collection","unknown","config","use",fail=True)
        self.assertEqual(defaults.read()["collection"],"finance-id")
        paper=self.root/"paper.md"
        paper.write_text("My test paper")
        self.cli("add",paper)
        self.assertEqual(len(self.cli("library","list")),1)
        with chdir(self.library/"reference"):
            self.assertEqual(self.cli("library","list"),[])
            self.assertEqual(len(self.cli("--collection","finance-id","library","list")),1)
        self.assertEqual(len(self.cli("collections","list")["items"]),2)
        self.cli("config","clear-defaults")
        self.assertFalse(defaults.path().exists())
        self.assertTrue((self.state/"registry.sqlite3").exists())

    def test_repeated_state_selector_keeps_only_its_own_collection(self):
        initialize(self.state,self.library)
        selector=("--installation", self.state)
        self.cli(*selector,"collections","create","finance-id")
        self.cli(*selector,"--collection","finance-id","collections","rename","Finance")
        self.cli(*selector,"--collection","finance","config","use")
        self.assertEqual(self.cli(*selector,"config","defaults")["defaults"]["collection"],"finance-id")
        self.assertEqual(self.cli(*selector,"status")["collection"],"finance-id")
        self.assertEqual(self.cli(*selector,"--collection","reference","status")["collection"],"reference")
        with patch.dict(os.environ,DOCSRC_INSTALLATION=str(self.state)):
            self.assertEqual(self.cli("status")["collection"],"finance-id")
        other=self.root/"other"
        initialize(other,self.root/"other-library")
        self.cli("--installation",other,"collections","create","finance-id")
        self.assertIn("select a collection explicitly",self.cli("--installation",other,"status",fail=True))
        with patch.dict(os.environ,DOCSRC_INSTALLATION=str(other)):
            self.assertEqual(self.cli("status")["collection"],"finance-id")

    def test_stale_identity_never_initializes_or_retargets(self):
        initialize(self.state,self.library)
        self.cli("--installation",self.state,"config","use")
        self.state.rename(self.root/"old")
        self.assertIn("Cannot verify",self.cli("init",fail=True))
        self.assertFalse(self.state.exists())
        initialize(self.state,self.root/"replacement")
        self.assertIn("ID mismatch",self.cli("library","list",fail=True))
        defaults.path().write_text("invalid")
        self.assertIn("Invalid defaults",self.cli("status",fail=True))
        self.cli("--installation",self.state,"config","use")
        self.assertEqual(self.cli("library","list"),[])
