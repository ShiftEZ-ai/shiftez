import type React from 'react'
import { cx } from './utils'

type CheckboxProps = Omit<React.InputHTMLAttributes<HTMLInputElement>, 'onChange'> & {
  label?: React.ReactNode
  onCheckedChange?: (checked: boolean) => void
}

export function Checkbox({ label, className, onCheckedChange, ...props }: CheckboxProps) {
  return <label className={cx('v2-check', className)}>
    <input {...props} type="checkbox" onChange={event => onCheckedChange?.(event.currentTarget.checked)} />
    {label ? <span>{label}</span> : null}
  </label>
}
