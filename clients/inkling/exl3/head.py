import types
import torch
from safetensors import safe_open

def use_host_head(model, directory):
    head=model.modules[model.logit_layer_idx]
    def load(self,device,**kwargs):
        self.device=torch.device(device)
        with safe_open(directory/'dense-text.safetensors',framework='pt') as f:
            self.host_weight=f.get_tensor(self.key+'.weight').float()
        self.quant_type='fp16'
    def forward(self,x,params,out_dtype=None):
        x_cpu=x.float().cpu()
        logits=torch.nn.functional.linear(x_cpu,self.host_weight).to(device=x.device,dtype=out_dtype or self.out_dtype or torch.float16)
        if self.softcap: logits=self.softcap*torch.tanh(logits/self.softcap)
        return logits
    head.load=types.MethodType(load,head)
    head.forward=types.MethodType(forward,head)

def use_device_head(model,directory):
    head=model.modules[model.logit_layer_idx]
    def load(self,device,**kwargs):
        self.device=torch.device(device)
        with safe_open(directory/'dense-text.safetensors',framework='pt') as f:
            self.device_weight=f.get_tensor(self.key+'.weight').to(device)
        self.quant_type='fp16'
    def forward(self,x,params,out_dtype=None):
        logits=torch.nn.functional.linear(x.half(),self.device_weight)
        if self.softcap:logits=self.softcap*torch.tanh(logits/self.softcap)
        return logits.to(out_dtype or self.out_dtype or torch.float16)
    head.load=types.MethodType(load,head)
    head.forward=types.MethodType(forward,head)
