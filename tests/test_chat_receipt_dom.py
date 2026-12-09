"""Execute the shipped chat-page operation on rendered conversation and message fixtures."""
import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("node"), "Node.js executes the page operation offline")
class ChatReceiptDOM(unittest.TestCase):
    def test_verified_thread_message_and_bounded_absence(self):
        fixture = r"""
const fs=require("node:fs"), vm=require("node:vm"), assert=require("node:assert/strict");
const plan=JSON.parse(fs.readFileSync("plan.json","utf8"));
const script=fs.readFileSync("chat-receipt.js","utf8");
function node(innerText="", cls="", tagName="DIV") {
  const n={innerText,tagName,children:[],matches:new Map(),attrs:{},value:"",
    getClientRects:()=>[1],getAttribute(key){return this.attrs[key]},
    querySelectorAll(q){return this.matches.get(q)||[]}, closest(q){return this.ancestors?.[q]||null},
    classList:{contains(k){return cls.split(" ").includes(k)}}};
  return n;
}
function map(n, selector, ...nodes){n.matches.set(selector,nodes); return nodes[0]}
function mount(n, props){n.__vue__={$props:props};return n}
const document=node();document.body=node();
const root=map(document,".chat-container", node());
const account=map(document,".user-nav .nav-figure .label-text",node("Account"));
const scroller=map(root,".chat-user .user-list-content",node());Object.assign(scroller,{scrollTop:0,clientHeight:100,scrollHeight:300});
const selectedLabel=map(root,".label-list .selected",node("全部"));
const input=map(root,".boss-search-input",node());map(root,".filter-item .ui-dropmenu-label",node("AI筛选"));
const box=map(root,".chat-conversation",node()),base=map(box,".top-info-content .base-info",node());
const peer=map(base,".name-content .name-text",node("Recruiter"));
map(base,":scope > span:not([class])",node("Employer"));
const bound=map(box,".chat-position-content",node());
bound.__vue__={conversation$:{encryptJobId:"role-1",uniqueId:"thread-role-1",friendId:"peer-role-1",
  name:"Recruiter",brandName:"Employer",jobName:"Vacancy"}};
map(bound,".position-name",node("Vacancy"));
const list=map(box,".chat-record .im-list",node());
const run=vm.runInNewContext(script,{document,location:new URL("https://www.zhipin.com/web/geek/chat"),URL,
  getComputedStyle:()=>({visibility:"visible"})});
const ref={jobId:"role-1",title:"Vacancy",company:"Employer",boss_name:"Recruiter\n在线",account_name:"Account"};
const clock=1800000000123;
function row(id,name,firm,index,selected=false) {
  const el=node("",selected?"friend-content selected":"friend-content");
  const identity=map(el,".title-box .name-box",node());
  const label=map(identity,".name-text",node(name,"","SPAN"));
  identity.children=[label,node(firm,"","SPAN")];
  el.parentElement=mount(node(),{source:{uniqueId:"thread-"+id,encryptJobId:id,friendId:"peer-"+id,
    brandName:firm,name,lastTS:clock-index*1000,lastMsgId:"last-"+id,isTop:0}});
  el.ancestors={li:mount(node(),{index})};let clicks=0;el.click=()=>{clicks++};el.clicks=()=>clicks;return el;
}
const first=row("role-1","Recruiter","Employer",0,true), second=row("role-2","Other","Other company",1);
map(scroller,".friend-content",first,second);map(scroller,".friend-content.selected",first);
function message(id,time,opts={}){
  const data={mid:id,toId:"peer-role-1",friendId:"peer-role-1",isSelf:true,received:true,messageType:"text",time,...opts.msg};
  const n=mount(node(),{message:data}); n.attrs["data-mid"]=id;
  const receipt=mount(node(opts.label||"送达",opts.cls||"status-delivery"),{mid:id});
  map(n,".message-status",receipt);map(n,".text-content",node("Sent text"));return n;
}
const ok=message("out",clock);
map(list,".message-item.item-myself[data-mid]",ok,message("out-old",clock-86400000,{label:"已读",cls:"status-read"}),
  message("incoming",clock,{msg:{isSelf:false}}),message("other-peer",clock,{msg:{toId:"other"}}),
  message("waiting",clock,{label:"发送中",cls:"sending"}),message("local",clock,{msg:{received:false}}),
  message("seconds-only",Math.floor(clock/1000)),message("system",clock,{msg:{messageType:"card"}}));
const request=(op,patch={})=>run(plan,op,{...ref,...patch},"chrome",false);
assert.equal(request("guard").account,"Account");
assert.equal(request("guard",{account_name:"another"}).error,"account_mismatch");
assert.equal(request("lookup").job_id,"role-1");
assert.equal(request("lookup").last_message_id,"last-role-1");
assert.equal(request("select",{conversation_key:"another"}).status,"unverified");
assert.equal(request("select",{conversation_key:"thread-role-1"}).status,"selected");
const result=request("messages",{conversation_key:"thread-role-1"});
assert.equal(result.job_id,"role-1"); assert.equal(result.conversation_key,"thread-role-1");
assert.deepEqual(Array.from(result.outgoing,m=>[m.message_id,m.sent_at_ms,m.status]),
  [["out",clock,"delivered"],["out-old",clock-86400000,"read"]]);
assert.ok(!JSON.stringify(result).includes("Sent text"));
const history=[message("before",clock-2000,{msg:{isSelf:false}}),ok];
map(list,".message-item",...history);
assert.deepEqual(Array.from(request("messages",{conversation_key:"thread-role-1"}).visible_message_ids),["before","out"]);
map(list,".message-item",...history.reverse());
assert.equal(request("messages",{conversation_key:"thread-role-1"}).visible_message_ids.length,0);

const outbound=message("new-greeting",clock,{msg:{fromId:"my-id",bizType:101,type:3,bodyType:1}});
const title="你与该职位竞争者PK情况",article={title,url:"https://m.zhipin.com/mpa/html/props/transit?targetId=role-1"};
const data={isSelf:false,fromId:"peer-role-1",toId:"my-id",messageType:"articles",bizType:317,type:4,bodyType:16,
  received:true,mid:"return-card",time:clock+16,friendId:"peer-role-1",articles:[article]};
const card=mount(node(title,"item-friend"),{message:data});card.attrs["data-mid"]=data.mid;
const caption=map(card,".message-card-top-title",node(title));
map(list,".message-item",outbound,card);map(list,".message-item.item-myself[data-mid]",outbound);
const cardProof=()=>request("messages",{conversation_key:"thread-role-1"}).outgoing[0].first_contact_card;
assert.equal(cardProof().job_id,"role-1");
assert.equal(cardProof().message_id,"return-card");
assert.equal(cardProof().sent_at_ms,clock+16);
article.url="https://m.zhipin.com/mpa/html/props/transit?targetId=another";assert.equal(cardProof().job_id,"another");
article.url+="&targetId=role-1";assert.equal(cardProof().job_id,"");
article.url="https://unrelated.invalid/mpa/html/props/transit?targetId=role-1";assert.equal(cardProof().job_id,"");
caption.innerText="ordinary text";assert.equal(cardProof(),undefined);caption.innerText=title;
data.toId="another";assert.equal(cardProof(),undefined);data.toId="my-id";
data.bizType=0;assert.equal(cardProof(),undefined);data.bizType=317;
map(list,".message-item",outbound,message("intervening",clock+1),card);assert.equal(cardProof(),undefined);

const absent={jobId:"missing",boss_name:"Missing",company:"New"};
assert.equal(request("lookup",absent).recent_prefix_since_ms,clock-1000);
assert.equal(request("lookup",{jobId:"missing"}).recent_prefix_since_ms,undefined);
input.value="filter";assert.equal(request("lookup",absent).recent_prefix_since_ms,undefined);input.value="";
selectedLabel.innerText="未读";assert.equal(request("lookup",absent).recent_prefix_since_ms,undefined);selectedLabel.innerText="全部";
second.ancestors.li.__vue__.$props.index=3;assert.equal(request("lookup",absent).recent_prefix_since_ms,clock);
map(scroller,".friend-content",first,row("role-1","Recruiter","Employer",1));
assert.equal(request("lookup").status,"ambiguous");
map(scroller,".friend-content",first,second);peer.innerText="Previous";
assert.equal(request("messages",{conversation_key:"thread-role-1"}).status,"loading");
assert.equal(first.clicks(),0);
peer.innerText="Recruiter";
const searchTop=map(root,".chat-user .boss-search-top",node());
const contactBox=map(searchTop,".boss-search-result",node()),hit=node();
const hname=map(hit,".boss-name",node("Recruiter"));
map(hit,".company-name",node("Employer"));map(hit,".job-city",node("Vacancy"));
map(contactBox,".search-ul > .search-list",hit);
const contactInput=map(searchTop,".boss-search-container input.boss-search-input",node());
contactInput.value="Employer"; contactInput.placeholder="搜索30天内的联系人";
let picked=0;hit.click=()=>picked++;
const backing={...first.parentElement.__vue__.$props.source,jobName:"Vacancy"};
const searchState=searchTop.__vue__={$data:{searchList:[backing],loading:false,firstLoadingEnd:true,content:"Employer"}};
const byCompany={search_by:"company"};
map(scroller,".friend-content",second);
assert.equal(request("lookup").status,"absent");
assert.equal(request("search_lookup",byCompany).job_id,"role-1");
searchState.$data.loading=true;assert.equal(request("search_lookup",byCompany).status,"loading");
searchState.$data.loading=false;hname.innerText="Other";assert.equal(request("search_lookup",byCompany).status,"ambiguous");
hname.innerText="Recruiter";assert.equal(request("select",{...byCompany,conversation_key:"thread-role-1"}).status,"selected");
assert.equal(picked,1);
assert.equal(request("messages",{...byCompany,conversation_key:"thread-role-1"}).status,"ready");
bound.__vue__.conversation$.encryptJobId="different";assert.equal(request("messages",{...byCompany,conversation_key:"thread-role-1"}).status,"loading");

"""
        subprocess.run(["node", "-e", fixture], cwd=Path(__file__).resolve().parents[1],
                       check=True, capture_output=True, encoding="utf-8")
