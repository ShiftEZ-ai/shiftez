/** Configuration › Messages & alerts › Email: how the department sends (admins), and each coordinator's own Microsoft
 *  mailbox. Passwords and client secrets stay on the server: the page says only whether they are set. */
import {el,armed,badge,button,helpHeading,note,notify,ruleFacts,sectionHead,unavailableNote,type Choice} from './dom.js';
import {command,get,readOutcome} from './api.js';
import {helpOf,kindLabel} from './config_kinds.js';
import {choicesOf,emailOptions,SENDER_WORDS} from './email_choice.js';
import {skeleton} from './loading.js';
import {draw,type SettingsHost} from './settings_pages.js';
import {drawnBase} from './settings_base.js';
import {defOf} from './settings_defs.js';
import {numberControl,selectControl,switchControl,textControl,type SettingEntry} from './settings_rows.js';
import {EMAIL_SETTINGS_LIMITS,type EmailSettings,type EmailSettingsStatus} from './generated.js';

const CLOUD_WORDS:Record<NonNullable<EmailSettings['m365_cloud']>,string>={global:'Worldwide',us_gov:'US Government',china:'China'};

/** `outcome`: how a return from Microsoft's sign-in went. */
export async function emailPage(target:HTMLElement,host:SettingsHost,admin:boolean,current:()=>boolean,outcome:string|null){
  const mailbox=mailboxPanel();
  if(!admin)target.append(sectionHead(helpHeading(el('h2',{},kindLabel('email')),helpOf('email',false))),mailbox);
  else{
    const s=await get<EmailSettingsStatus>('/api/email/settings',{fresh:true});if(!current())return;
    settings(target,host,s,mailbox);
  }
  if(outcome==='connected')notify('Mailbox connected.');
  else if(outcome)notify('Microsoft did not connect the mailbox. Try again, or ask your Microsoft administrator to allow it.','error');
}

function settings(target:HTMLElement,host:SettingsHost,s:EmailSettingsStatus,mailbox:HTMLElement){
  const v=s.value as Required<EmailSettings>,d=(k:string)=>defOf('email',k),dept=host.me().department;
  const text=(k:keyof EmailSettings,o:Record<string,unknown>={}):SettingEntry=>[k,textControl(d(k),v[k],{required:false,...o})];
  const number=(k:keyof typeof EMAIL_SETTINGS_LIMITS):SettingEntry=>[k,numberControl(d(k),v[k],{...(EMAIL_SETTINGS_LIMITS[k] as {min:number;max?:number})})];
  const onOff=(k:keyof EmailSettings):SettingEntry=>[k,switchControl(d(k),v[k])];
  const pick=(k:keyof EmailSettings,choices:Choice[]):SettingEntry=>[k,selectControl(d(k),v[k],choices)];
  const entries:SettingEntry[]=[onOff('announcement_default'),pick('default_sender',choicesOf(SENDER_WORDS)),
    pick('event_invites',[{value:'without_calendar_link',label:'Only people without a calendar link'},{value:'everyone',label:'Everyone'}]),
    pick('recipient_header',[{value:'Bcc',label:'Hidden (Bcc)'},{value:'To',label:'Visible (To)'}]),
    onOff('smtp_enabled'),text('sender_name',{maxLength:160}),text('sender_address',{type:'email',maxLength:254}),text('reply_to',{type:'email',maxLength:254}),
    text('smtp_username',{maxLength:254,autocomplete:'off'}),text('smtp_host',{maxLength:253,placeholder:'smtp.example.org',spellcheck:'false'}),number('smtp_port'),onOff('smtp_starttls'),
    onOff('m365_enabled'),text('m365_tenant_id',{maxLength:253,pattern:'[A-Za-z0-9.\\-]*',spellcheck:'false'}),text('m365_client_id',{maxLength:100,pattern:'[A-Za-z0-9\\-]*',spellcheck:'false'}),
    pick('m365_cloud',choicesOf(CLOUD_WORDS)),number('oauth_flow_minutes'),
    number('batch_size'),number('send_interval_seconds'),number('timeout_seconds'),number('max_attempts'),number('retry_base_seconds'),number('retry_max_seconds')];
  const base={dept:drawnBase({id:dept.id,revision:s.revision})};  // Undo of another section's save moves it
  const input=(k:string)=>entries.find(e=>e[0]===k)![1].named as HTMLInputElement;
  // What only whoever runs the server can set: said while the setting that needs it is on.
  const password=note('The mail server’s password is not set on this server. Ask whoever runs it to set ROTA_SMTP_PASSWORD and ROTA_SMTP_HOST.','warning');
  const secret=note('Microsoft sending needs two values only whoever runs this server can set: ROTA_M365_CLIENT_SECRET and ROTA_DATA_KEY.','warning');
  draw(target,host,{kind:'email',what:'email settings',title:'Save email settings',says:'Applies to the next email sent.',confirm:'Save settings',done:'Email settings saved.',noHistory:true,
    saved:v,entries,notices:[password,secret],below:[mailbox],
    // The contract's own rules across fields (EmailSettings.configured_channels), said on the field.
    check:now=>{
      const smtp=now.smtp_enabled===true,microsoft=now.m365_enabled===true,user=!!now.smtp_username;
      password.hidden=!smtp||!user||s.smtp_password_configured;secret.hidden=!microsoft||s.m365_client_secret_configured&&s.data_key_configured;
      input('sender_address').setCustomValidity(smtp&&!now.sender_address?'Enter the address emails are sent from.':'');
      input('smtp_host').setCustomValidity(smtp&&!user&&!now.smtp_host?'Enter the mail server, or a username for the one set on this server.':'');
      input('m365_tenant_id').setCustomValidity(microsoft&&!now.m365_tenant_id?'Enter your Microsoft tenant.':'');
      input('m365_client_id').setCustomValidity(microsoft&&!now.m365_client_id?'Enter the application ID.':'');
      input('retry_max_seconds').setCustomValidity(Number(now.retry_max_seconds)<Number(now.retry_base_seconds)?'At least the wait before the second try.':'');},
    command:'email.settings',base,
    send:(value,reason)=>command('email.settings',{value,reason},dept.id,base.dept.revision),at:[dept.updated_at]});
}

/** This person's own Microsoft mailbox: consent is given on Microsoft's page, and only they can send from it. */
function mailboxPanel():HTMLElement{
  const body=el('div'),panel=el('section',{class:'panel mailbox'},sectionHead('Your Microsoft mailbox'),body);
  const paint=(connected:boolean,on:boolean)=>{
    body.replaceChildren(ruleFacts([['Status',connected?badge('Connected','ok'):badge('Not connected','neutral')]]),
      el('div',{class:'form-footer'},connected?armed(button('Disconnect',async()=>{
        await command('email.microsoft.disconnect',{reason:'Mailbox disconnected'});paint(false,on);notify('Mailbox disconnected.');},'ghost'),'Disconnect?')
        :button('Connect with Microsoft',async()=>{
          const {authorization_url}=await command<{authorization_url:string}>('email.microsoft.connect',{reason:'Mailbox connected'});location.assign(authorization_url);},'secondary',{disabled:!on,why:'Microsoft sending is off for this department.'})));
  };
  const load=async()=>{
    body.replaceChildren(skeleton('line','Loading your mailbox…'));
    const read=await readOutcome(()=>Promise.all([get<{connected:boolean}>('/api/email/microsoft',{fresh:true}),emailOptions()]),()=>false);
    if(read.status==='unavailable')body.replaceChildren(unavailableNote('your mailbox',read.error,{retry:()=>void load(),what:'your mailbox'}));
    else paint(read.data[0].connected,read.data[1].senders.includes('microsoft'));
  };
  void load();return panel;
}
