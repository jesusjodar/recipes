"""Local CUDA inference for grant-ai/Inkling-2-Mini-EXL3."""
import argparse, json, types, weakref
from pathlib import Path
import numpy as np
import torch
from jinja2 import Environment
from safetensors import safe_open
from exllamav3 import Config, Model, Cache, Tokenizer, Generator
from exllamav3.generator.sampler import ArgmaxSampler, TopPSampler
from exllamav3.util.tensor import get_for_device

ROOT=Path(__file__).resolve().parent
MODEL=ROOT/'cuda-model'
def connect_head(draft, target):
    visits=target.config.loop_layer_map()
    ids=draft.config.target_layer_ids
    assert ids == [5,23,41,48] and len(visits)==48
    assert draft.config.vocab_size==target.config.vocab_size and draft.config.hidden_size==target.config.hidden_size
    draft.draft_verifier_params.update(export_state_layers={(visits[i],visits[:i].count(visits[i])) for i in ids[:-1]}, export_state_norm_keys={'model.llm.norm'})
    draft.attached_model=weakref.ref(target)
    draft.input_layer.attached_model=weakref.ref(target)

def load_shortlist(draft, target, shared):
    import os
    from shared_shortlist import project
    head = target.modules[target.logit_layer_idx]
    ids=np.fromfile(MODEL/'dflash2/df2-vocab-32k.u32',dtype='<u4').astype('int64')
    assert len(np.unique(ids))==len(ids)==32768 and ids.max()<draft.config.vocab_size
    if not shared:
        with safe_open(MODEL/'dense-text.safetensors',framework='pt') as f:
            w=f.get_tensor('model.llm.unembed.weight')[torch.from_numpy(ids)].to('cuda')
    vocab=torch.from_numpy(ids).to('cuda')
    def propose(self,state,params):
        hidden=state[:,1:].contiguous()
        logits=(project(hidden,head,vocab) if shared else torch.nn.functional.linear(hidden.to(w.dtype),w)).float()
        unary,cols=torch.topk(logits,self.selector.top_k,dim=-1,sorted=False)
        dev=self.selector.device
        anchor=get_for_device(params,'dflash2_anchor_ids',dev)[:,-1]
        conf_requested=params.get('export_draft_conf',False)
        out,conf=self.selector.walk_candidates(hidden,unary,vocab[cols],anchor,return_confidence=conf_requested)
        if conf_requested:params['draft_conf']=conf
        return out
    draft.sample_from_state=types.MethodType(propose,draft)

@torch.inference_mode()
def load_agent(context,bits,vbits=None,shared=False):
    import os
    from exllamav3.modules.attention_fn import triton_paged
    triton_paged._qc_staging_pages = 48 if shared else int(os.getenv("EXL3_QC_STAGING_PAGES", "256"))
    from types import SimpleNamespace
    from exllamav3 import CacheLayer_quant
    args=SimpleNamespace(model="grant",offload=0,head="packed",image=None,draft=3,context=context,adaptive=False)
    model_dir=MODEL
    cfg=Config.from_directory(str(model_dir))
    cfg.infer_params.embed_stream_from_disk=True
    if args.offload:cfg.infer_params.moe_cpu_offload=args.offload
    model=Model.from_config(cfg)
    if args.model=="grant":
        from head import use_device_head
        if args.head=='dense':use_device_head(model,MODEL)
        else:
            from packed_head import setup
            setup(model,ROOT/'grant')
    torch.set_num_threads(6)
    tok=Tokenizer.from_config(cfg)
    media=None
    if args.image:
        from PIL import Image
        vision=Model.from_config(cfg,component='vision')
        vision.load(device='cuda:0')
        with Image.open(args.image) as img:media=vision.get_image_embeddings(tok,img.convert('RGB'))
        vision.unload()
        del vision
        torch.cuda.empty_cache()
    dc=(cfg if args.model=='turbo' else Config.from_directory(str(MODEL/'dflash2'))) if args.draft else None
    dm=Model.from_config(dc,component='mtp' if args.model=='turbo' else 'text') if dc else None
    ds=Cache(dm,max_num_tokens=args.context,max_batch_size=1,max_history=7) if dm else None
    cache=Cache(model,max_num_tokens=args.context,max_batch_size=1,max_history=7,**(dict(layer_type=CacheLayer_quant,k_bits=bits,v_bits=bits if vbits is None else vbits) if bits else {}))
    if dm:
        if args.model=='grant':
            dm.attach_to=types.MethodType(connect_head,dm)
            dm.attach_to(model)
        dm.load(device='cuda:0',max_chunk_size=256)
    model.load(device='cuda:0',max_chunk_size=256)
    if dm and args.model=='grant':
        original_lookup=dm.input_layer.forward
        norm=model.modules[1]
        def lookup(x,params,out_dtype=None):
            raw=original_lookup(x,params,out_dtype)
            return norm.forward(raw.to(norm.device),{},out_dtype=torch.half)
        dm.input_layer.forward=lookup
        load_shortlist(dm,model,shared)
    g=Generator(model=model,cache=cache,tokenizer=tok,draft_model=dm,draft_cache=ds,num_draft_tokens=args.draft,dynamic_draft_tokens=args.adaptive,max_batch_size=1,max_chunk_size=256,recurrent_cache_size=1024**3,recurrent_checkpoint_interval_pp=2048)
    env=Environment()
    env.filters["tojson"] = lambda value, **kw: json.dumps(value,ensure_ascii=False,**kw)
    template=env.from_string((model_dir/'chat_template.jinja').read_text().replace('{% generation %}','').replace('{% endgeneration %}','').replace('{%- generation -%}','').replace('{%- endgeneration -%}',''))
    return g,tok,template
