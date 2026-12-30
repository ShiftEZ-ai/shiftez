import { describe, expect, it } from 'vitest'
import { DetailsHost } from './DetailsHost'
describe('DetailsHost', () => { it('exports a typed registry host', () => expect(DetailsHost).toBeTypeOf('function')) })
