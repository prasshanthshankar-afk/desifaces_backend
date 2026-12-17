"""Exercise generated graph nodes with fake dependencies; no service or DB writes."""
import asyncio
import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock
from translation_rollout_policy import translation_review_mode

PILOT="12345678-1234-1234-1234-123456789abc"
OTHER="12345678-1234-1234-1234-123456789abd"
BASE={"DF_RUNTIME_ENV":"production","DF_UNIFIED_TRANSLATION_ENGINE_ENABLED":"true",
      "DF_PROD_UNIFIED_TRANSLATION_PILOT_ENABLED":"true","DF_PROD_UNIFIED_TRANSLATION_USER_IDS":PILOT}
CANDIDATE=Path(sys.argv.pop(1)) if len(sys.argv)>1 else Path(__file__).parent/"test-candidate"

def module(name,**kw):
    m=types.ModuleType(name);m.__dict__.update(kw);return m
class NS(types.SimpleNamespace):
    def model_dump(self,**kw):return self.__dict__
class Brief:
    @staticmethod
    def model_validate(raw):return NS(**raw)
class Plan:
    @staticmethod
    def model_validate(raw):return raw
class States:
    AWAITING_REVIEW=NS(value="awaiting_review");READY=NS(value="ready")
    PLANNING=NS(value="planning");RETRIEVING=NS(value="retrieving");CRITIQUING=NS(value="critiquing")
class Builder:
    def __init__(self,*a):self.nodes={};self.edges={}
    def add_node(self,k,fn):self.nodes[k]=fn
    def add_edge(self,*a):pass
    def add_conditional_edges(self,k,fn,*a):self.edges[k]=fn
    def compile(self,**kw):return self
class Rejected(Exception):pass

def load_graph():
    approved_route=AsyncMock()
    reply={"value":{"approved":True},"payload":None}
    def interrupt(p):reply["payload"]=p;return reply["value"]
    mocks={
      "langgraph.graph":module("langgraph.graph",END="end",START="start",StateGraph=Builder),
      "langgraph.types":module("langgraph.types",interrupt=interrupt),
      "df_contracts.v3.director":module("df_contracts.v3.director",CreativeBrief=Brief,CreativeCritique=object,CreativeStoryPlan=Plan,DirectorRunState=States),
      "df_contracts.v3.story":module("df_contracts.v3.story",StoryGraph=object),
      "desifaces_shared.v3.creation_context":module("desifaces_shared.v3.creation_context",build_creation_context=lambda *a,**k:NS(),build_story_workspace=lambda *a,**k:NS()),
      "desifaces_shared.v3.english_source_policy":module("desifaces_shared.v3.english_source_policy",requires_translation=lambda s,t: bool(t and s.split("-")[0]!=t.split("-")[0])),
      "desifaces_shared.v3.translation_rollout_policy":module("desifaces_shared.v3.translation_rollout_policy",translation_review_mode=translation_review_mode),
      "desifaces_shared.v3.translation_route_contract":module("desifaces_shared.v3.translation_route_contract",TranslationRouteRejected=Rejected,resolve_approved_translation_route=approved_route),
      "desifaces_shared.v3.localization_contract":module("desifaces_shared.v3.localization_contract",canonical_turns_from_plan=lambda p:[],source_fingerprint=lambda *a:"f"*64),
    }
    name="desifaces_shared.v3.director_graph"
    spec=importlib.util.spec_from_file_location(name,CANDIDATE/"director_graph.py")
    g=importlib.util.module_from_spec(spec)
    mocks[name]=g
    with patch.dict(sys.modules,mocks):
        spec.loader.exec_module(g)
    compiler=NS(compile=AsyncMock(return_value=NS()))
    runtime=g.CreativeDirectorRuntime(retriever=None,planner=None,critic=None,compiler=compiler,localization_pool=object())
    return g.build_creative_director_graph(runtime),approved_route,reply,compiler,mocks

class GraphTests(unittest.TestCase):
    def state(self,owner):
        return {"owner_user_id":owner,"thread_id":"thread",
          "brief":{"locale":"en-US","constraints":{"source_dialogue_locale":"en-US","requested_output_locale":"hi-IN"}},
          "plan":NS(scenes=[NS(sequence=1,dialogue=[NS(sequence=1,speaker_ref="A",text="Hello",kind="speech")])]),
          "retrieved_context":{"structured":{"owner_user_id":owner}}}
    def test_legacy_keeps_human_review_but_not_provider_hitl(self):
        graph,route,reply,compiler,mocks=load_graph();state=self.state(OTHER)
        with patch.dict(sys.modules,mocks),patch.dict(os.environ,BASE,clear=True):
            self.assertEqual(graph.edges["plan"](state),"review")
            review=asyncio.run(graph.nodes["review"](state))
            self.assertEqual(reply["payload"]["translation_review_mode"],"legacy")
            self.assertTrue(review["review_approved"])
            self.assertEqual(review["approved_localized_turns"],[])
            route.assert_not_awaited()
            asyncio.run(graph.nodes["compile"]({**state,**review}))
            args=compiler.compile.await_args.kwargs["retrieved_context"]
            self.assertIsNone(args["_approved_hitl_localization"])
            self.assertEqual(args["_translation_review_owner"],OTHER)
    def test_pilot_and_dev_cannot_compile_without_approved_translation(self):
        for owner,env in ((PILOT,BASE),(OTHER,{**BASE,"DF_RUNTIME_ENV":"dev"})):
            graph,route,reply,compiler,mocks=load_graph();state=self.state(owner)
            with patch.dict(sys.modules,mocks),patch.dict(os.environ,env,clear=True):
                with self.assertRaisesRegex(ValueError,"hindi_hitl_dialogue_required"):
                    asyncio.run(graph.nodes["review"](state))
                self.assertEqual(reply["payload"]["translation_review_mode"],"hitl")
                route.assert_awaited_once()
                with self.assertRaisesRegex(ValueError,"localization_approval_required_before_compile"):
                    asyncio.run(graph.nodes["compile"]({**state,"review_approved":True}))
                compiler.compile.assert_not_awaited()
    def test_pilot_approved_dialogue_reaches_compiler_unchanged(self):
        graph,route,reply,compiler,mocks=load_graph();state=self.state(PILOT)
        turns=[{"turn_id":"1:1","speaker":"A","source_text":"Hello","text":"नमस्ते"}]
        reply["value"]={"approved":True,"localized_turns":turns,"target_locale":"hi-IN","source_fingerprint":"f"*64}
        with patch.dict(sys.modules,mocks),patch.dict(os.environ,BASE,clear=True):
            review=asyncio.run(graph.nodes["review"](state))
            asyncio.run(graph.nodes["compile"]({**state,**review}))
            self.assertEqual(compiler.compile.await_args.kwargs["retrieved_context"]["_approved_hitl_localization"]["turns"],turns)
    def test_legacy_review_can_reject(self):
        graph,route,reply,compiler,mocks=load_graph();state=self.state(OTHER)
        reply["value"]={"approved":False,"feedback":"Revise"}
        with patch.dict(sys.modules,mocks),patch.dict(os.environ,BASE,clear=True):
            review=asyncio.run(graph.nodes["review"](state))
            self.assertEqual(graph.edges["review"](review),"revise")
            compiler.compile.assert_not_awaited()

if __name__=="__main__":unittest.main(verbosity=2)
