"""Evaluate the published block-FP8 lm_head on Ampere using FP16 tensor cores."""
import types
import torch
import triton
import triton.language as tl
from safetensors import safe_open

@triton.jit
def _project(x,w,s,lut,y,M:tl.constexpr,N:tl.constexpr,K:tl.constexpr,BN:tl.constexpr):
    rows=tl.program_id(1)*16+tl.arange(0,16)
    cols=tl.program_id(0)*BN+tl.arange(0,BN)
    off=tl.arange(0,128)
    total=tl.full((16,BN),0,tl.float32)
    for b in range(K//128):
        k=b*128+off
        a=tl.load(x+rows[:,None]*K+k[None,:],mask=rows[:,None]<M,other=0)
        codes=tl.load(w+cols[:,None]*K+k[None,:],mask=cols[:,None]<N,other=0)
        values=tl.load(lut+codes.to(tl.int32)).to(tl.float32)
        scale=tl.load(s+(cols//128)*(K//128)+b,mask=cols<N,other=0)
        dense=(values*scale[:,None]).to(tl.float16)
        total=tl.dot(a,tl.trans(dense),total)
    tl.store(y+rows[:,None]*N+cols[None,:],total,mask=(rows[:,None]<M)&(cols[None,:]<N))

def setup(model,src):
    head=model.modules[model.logit_layer_idx]
    def load(self,device,**kwargs):
        self.device=torch.device(device)
        with safe_open(src/'dense-00001.safetensors',framework='pt') as f:
            self.packed=f.get_tensor(self.key+'.weight').view(torch.uint8).to(device)
            self.scale=f.get_tensor(self.key+'.weight_scale_inv').float().to(device)
        self.lut=torch.arange(256).byte().view(torch.float8_e4m3fn).float().half().to(device)
        self.quant_type='fp16'
    def forward(self,x,params,out_dtype=None):
        n,k=self.packed.shape
        a=x.reshape(-1,k).half().contiguous()
        result=torch.empty((a.shape[0],n),device=a.device,dtype=out_dtype or self.out_dtype or torch.float16)
        _project[(triton.cdiv(n,64),triton.cdiv(a.shape[0],16))](a,self.packed,self.scale,self.lut,result,a.shape[0],n,k,64)
        if self.softcap: result=self.softcap*torch.tanh(result/self.softcap)
        return result.view(*x.shape[:-1],n)
    head.load=types.MethodType(load,head)
    head.forward=types.MethodType(forward,head)
