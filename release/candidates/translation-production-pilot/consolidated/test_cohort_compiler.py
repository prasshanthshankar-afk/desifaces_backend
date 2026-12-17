"""Exercise real compiler policy with fake canonical persistence and pool."""
import asyncio
import importlib.util
import os
import sys
import types
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch, AsyncMock
from translation_rollout_policy import translation_review_mode

PILOT="12345678-1234-1234-1234-123456789abc"
OTHER="12345678-1234-1234-1234-123456789abd"
BASE={"DF_RUNTIME_ENV":"production","DF_UNIFIED_TRANSLATION_ENGINE_ENABLED":"true",
      "DF_PROD_UNIFIED_TRANSLATION_PILOT_ENABLED":"true","DF_PROD_UNIFIED_TRANSLATION_USER_IDS":PILOT}
CANDIDATE=Path(sys.argv.pop(1)) if len(sys.argv)>1 else Path(__file__).parent/"test-candidate"
NS=types.SimpleNamespace

def module(name,**kwargs):
    m=types.ModuleType(name);m.__dict__.update(kwargs);return m

class Rejected(Exception):pass
@asynccontextmanager
async def tx():yield
@asynccontextmanager
async def acquire():yield NS(transaction=tx)

def load():
    sink=AsyncMock(return_value=NS(participants=[])); route=AsyncMock()
    class Base:
        def __init__(self):self._pool=NS(acquire=acquire)
        async def compile(self,**kwargs):return await sink(**kwargs)
    modules={
      "df_contracts.v3.director":module("df_contracts.v3.director",CreativeBrief=object,CreativeStoryPlan=object,PlannedParticipant=object),
      "df_contracts.v3.story":module("df_contracts.v3.story",StoryGraph=object),
      "app.compiler":module("app.compiler",CanonicalStoryCompiler=Base),
      "app.localization_source_contract":module("app.localization_source_contract",validate_english_source=lambda v:None),
      "desifaces_shared.v3.english_source_policy":module("desifaces_shared.v3.english_source_policy",requires_translation=lambda s,t:bool(t and s.split("-")[0]!=t.split("-")[0])),
      "desifaces_shared.v3.translation_route_contract":module("desifaces_shared.v3.translation_route_contract",TranslationRouteRejected=Rejected,resolve_approved_translation_route=route),
      "desifaces_shared.v3.translation_rollout_policy":module("desifaces_shared.v3.translation_rollout_policy",translation_review_mode=translation_review_mode)
    }
    name="app.experience_compiler";spec=importlib.util.spec_from_file_location(name,CANDIDATE/"experience_compiler.py")
    m=importlib.util.module_from_spec(spec);modules[name]=m
    with patch.dict(sys.modules,modules):spec.loader.exec_module(m)
    return m.UserOwnedStoryCompiler(),sink,route
def inputs(owner,structured=None,approved=None):
    return {"brief":NS(locale="en-US",constraints={"source_dialogue_locale":"en-US","requested_output_locale":"hi-IN"}),
      "plan":NS(participants=[],scenes=[NS(sequence=1,dialogue=[NS(sequence=1,speaker_ref="A",text="Hello",kind="speech")])]),
      "retrieved_context":{"_translation_review_owner":owner,"structured":{"owner_user_id":structured or owner},"_approved_hitl_localization":approved}}
class CompilerTests(unittest.TestCase):
    def test_legacy_no_localization(self):
        c,s,r=load()
        with patch.dict(os.environ,BASE,clear=True):asyncio.run(c.compile(**inputs(OTHER)))
        s.assert_awaited_once();r.assert_not_awaited()
    def test_mismatched_auth_context_cannot_bypass(self):
        c,s,r=load()
        with patch.dict(os.environ,BASE,clear=True):
            with self.assertRaisesRegex(ValueError,"localization_approval_required_before_story_creation"):
                asyncio.run(c.compile(**inputs(OTHER,PILOT)))
        s.assert_not_awaited()
    def test_pilot_and_dev_no_bypass(self):
        for owner,env in ((PILOT,BASE),(OTHER,{**BASE,"DF_RUNTIME_ENV":"dev"})):
            c,s,r=load()
            with patch.dict(os.environ,env,clear=True):
                with self.assertRaisesRegex(ValueError,"localization_approval_required_before_story_creation"):
                    asyncio.run(c.compile(**inputs(owner)))
            s.assert_not_awaited()
    def test_legacy_already_approved_turn_not_discarded(self):
        approved={"target_locale":"hi-IN","turns":[{"turn_id":"1:1","speaker":"A","source_text":"Hello","text":"नमस्ते"}]}
        c,s,r=load()
        with patch.dict(os.environ,BASE,clear=True):asyncio.run(c.compile(**inputs(OTHER,approved=approved)))
        s.assert_awaited_once();r.assert_awaited_once()
        self.assertEqual(s.await_args.kwargs["retrieved_context"]["_approved_hitl_localization"],approved)
if __name__=="__main__":unittest.main(verbosity=2)
