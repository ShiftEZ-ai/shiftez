/** The dependency-free first module. The complete startup behavior stays in start_runtime.ts and is loaded only after
 * the browser's classic startup has painted the shell and issued its early reads. Keeping this decision module tiny
 * prevents signed-out visitors from downloading authenticated app, sign-in, and branding code up front. */
import {lazy} from './boot_lazy.js';

const runtime=lazy(()=>import('./start_runtime.js'));
const failed=()=>document.querySelector('script[type=module]')?.dispatchEvent(new Event('error'));
void runtime.load().catch(failed);
