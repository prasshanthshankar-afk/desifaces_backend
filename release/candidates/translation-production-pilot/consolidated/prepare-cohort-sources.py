#!/usr/bin/env python3
"""Generate a verified source overlay for the approved production translation cohort.

No Docker/DB/network calls. Never edits input files. The actual imported graph
must match the exact recorded DEV image source before this overlay can be used.
"""
import argparse
import hashlib
import json
from pathlib import Path

HERE=Path(__file__).resolve().parent
EXPECTED={
    "director_graph.py":"538592457f8be83411c576ee69ddf001cf9b4513",
    "experience_compiler.py":"7e3335ffe1f15aa0ff8825c1278749d02c6e841a",
    "MultiPersonDirector.tsx":"abd3beeb5d05f69b4ed131ffbc434694cf5bb7e2",
    "dev101_unified_translation.py":"9adc403e53db85dcc0a5af4dbb54049a0d2874b6",
}

def blob(b):return hashlib.sha1(b"blob "+str(len(b)).encode()+b"\0"+b).hexdigest()
def replace(s,old,new):
    if s.count(old)!=1:raise ValueError("PATCH_ANCHOR_MISMATCH:"+old[:80])
    return s.replace(old,new,1)

def patch_graph(s):
    s=replace(s,"from desifaces_shared.v3.english_source_policy import requires_translation",
              "from desifaces_shared.v3.english_source_policy import requires_translation\nfrom desifaces_shared.v3.translation_rollout_policy import translation_review_mode")
    s=replace(s,"        if requires_translation(source, target):\n            if runtime.localization_pool is None:",
              '        mode = translation_review_mode(state.get("owner_user_id"))\n        if mode == "hitl" and requires_translation(source, target):\n            if runtime.localization_pool is None:')
    s=replace(s,'            "revision_count": int(state.get("revision_count") or 0),\n        }\n        # Additive',
              '            "revision_count": int(state.get("revision_count") or 0),\n            "translation_review_mode": mode,\n        }\n        # Additive')
    s=replace(s,"        if requires_translation(review_source, review_target):\n            from .localization_contract",
              '        if mode == "legacy" and requires_translation(review_source, review_target):\n            payload["source_locale"] = review_source\n            payload["target_locale"] = review_target\n\n        if mode == "hitl" and requires_translation(review_source, review_target):\n            from .localization_contract')
    s=replace(s,"        requires_localization = requires_translation(source_locale, requested_locale)",
              '        requires_localization = mode == "hitl" and requires_translation(source_locale, requested_locale)')
    s=replace(s,"            if requires_translation(source_locale, target_locale):\n                if (",
              '            if requires_translation(source_locale, target_locale) and (\n                translation_review_mode(state.get("owner_user_id")) == "hitl"\n                or state.get("approved_target_locale")\n            ):\n                if (')
    # Force human review for both modes. Only the additional translation approval
    # changes; no approval bypass and no alteration of previously approved text.
    s=replace(s,'                **dict(state.get("retrieved_context") or {}),\n                "_approved_speaker_genders"',
              '                **dict(state.get("retrieved_context") or {}),\n                "_translation_review_owner": state.get("owner_user_id"),\n                "_approved_speaker_genders"')
    return s

def patch_compiler(s):
    s=replace(s,"from desifaces_shared.v3.english_source_policy import requires_translation",
              "from desifaces_shared.v3.english_source_policy import requires_translation\nfrom desifaces_shared.v3.translation_rollout_policy import translation_review_mode")
    s=replace(s,"        if needs_localization:\n            if (",
              '''        # Owner is provided by the authenticated graph, never by the client or LLM.
        owner = retrieved_context.get("_translation_review_owner")
        structured = retrieved_context.get("structured") or {}
        mode = (
            translation_review_mode(owner)
            if owner is not None and str(owner) == str(structured.get("owner_user_id"))
            else "hitl"
        )
        if needs_localization and (mode == "hitl" or localization):
            if (''')
    return s

def patch_route(s):
    s=replace(s,"from app.services.unified_translation_director import parse_director_snapshot",
              "from desifaces_shared.v3.translation_rollout_policy import translation_review_mode\nfrom app.services.unified_translation_director import parse_director_snapshot")
    s=replace(s,'    No database or provider access, identity disclosure, or legacy routing\n    decision is made here.',
              '    No database or provider access or user identity disclosure is made here.')
    s=replace(s,'    return {"unified_translation_enabled": bool(eligible)}',
              '    return {"unified_translation_enabled": bool(eligible),\n            "translation_review_mode": translation_review_mode(owner)}')
    return s

def patch_web(s):
    s=replace(s,'  const [run, setRun] = useState<any>(null);',
              '''  const [run, setRun] = useState<any>(null);
  const [translationReviewCapability, setTranslationReviewCapability] = useState<{threadId:string; mode:"hitl"|"legacy"} | null>(null);
  const reviewThreadId = String(run?.thread_id || run?.run_id || "").trim();
  const checkpointMode = run?.interrupt?.translation_review_mode;
  const legacyTranslationReview = checkpointMode === "legacy" ||
    (checkpointMode !== "hitl" && translationReviewCapability?.threadId === reviewThreadId &&
      translationReviewCapability?.mode === "legacy");
  useEffect(() => {
    setTranslationReviewCapability(null);
    if (!reviewThreadId || run?.state !== "awaiting_review" ||
        checkpointMode === "hitl" || checkpointMode === "legacy") return;
    // Existing saved review checkpoints predate the server mode. Resolve
    // against authenticated API capability, never infer legacy from a 403.
    let cancelled = false;
    void dfFetch<any>("audio", "/api/audio/dev101/translation-batches/capability")
      .then((capability) => {
        if (!cancelled && (capability?.translation_review_mode === "hitl" ||
            capability?.translation_review_mode === "legacy")) {
          setTranslationReviewCapability({threadId: reviewThreadId, mode: capability.translation_review_mode});
        }
      }).catch(() => {}); // Fail closed: the backend review remains authoritative.
    return () => { cancelled = true; };
  }, [reviewThreadId, run?.state, checkpointMode]);''')
    s=replace(s,'    if (!run || clean(run.state) !== "awaiting_review") return;\n\n    const interrupt',
              '    if (!run || clean(run.state) !== "awaiting_review" || legacyTranslationReview) return;\n\n    const interrupt')
    s=replace(s,'        targetLocale && sourceLocale &&\n        needsCrossLanguageTranslation(sourceLocale, targetLocale)',
              '        !legacyTranslationReview && targetLocale && sourceLocale &&\n        needsCrossLanguageTranslation(sourceLocale, targetLocale)')
    s=replace(s,'    run && reviewSourceLocale && reviewTargetLocale &&\n    needsCrossLanguageTranslation(reviewSourceLocale, reviewTargetLocale)',
              '    !legacyTranslationReview && run && reviewSourceLocale && reviewTargetLocale &&\n    needsCrossLanguageTranslation(reviewSourceLocale, reviewTargetLocale)')
    return s

def generate(inputs,out):
    sources={}
    for name,expected in EXPECTED.items():
        raw=(inputs/name).read_bytes()
        if blob(raw)!=expected:raise ValueError("SOURCE_IDENTITY_MISMATCH:"+name)
        sources[name]=raw.decode("utf-8")
    patches={"director_graph.py":patch_graph,"experience_compiler.py":patch_compiler,
             "MultiPersonDirector.tsx":patch_web,"dev101_unified_translation.py":patch_route}
    result={name:patches[name](s) for name,s in sources.items()}
    result["translation_rollout_policy.py"]=(HERE/"translation_rollout_policy.py").read_text()
    for name,s in result.items():
        if name.endswith(".py"):compile(s,name,"exec")
    out.mkdir(mode=0o700,parents=False,exist_ok=False)
    for name,s in result.items():(out/name).write_text(s)
    receipt={"baseline_git_blob_sha1":EXPECTED,
             "candidate_sha256":{name:hashlib.sha256(s.encode()).hexdigest() for name,s in result.items()},
             "deployment_authorized":False}
    (out/"cohort-overlay-receipt.json").write_text(json.dumps(receipt,indent=2))
    return receipt

if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("inputs",type=Path);p.add_argument("output",type=Path)
    a=p.parse_args();print(json.dumps(generate(a.inputs,a.output),indent=2))
