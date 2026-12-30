import type React from 'react'
import { Popover } from './Popover'
export function HelpPopover({ label }: { label: React.ReactNode }) { return <Popover label="?">{label}</Popover> }
