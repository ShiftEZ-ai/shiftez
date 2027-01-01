import {describe,expect,it} from 'vitest'
import {scopedKey} from './core/query/client'
import {resolveRoute} from './routes/manifest'
describe('v2 foundation contracts',()=>{
 it('scopes query keys by organisation and department',()=>expect(scopedKey('org-1','dept-2','people','list')).toEqual(['org','org-1','dept','dept-2','people','list']))
 it('resolves committed aliases without glob imports',()=>expect(resolveRoute('/rota')?.path).toBe('/schedule'))
})
