import type { ReactNode } from 'react'
import { usePermissions } from '../../hooks/usePermissions'

export function SoloItMaster({ children }: { children: ReactNode }) {
  const { isItMaster } = usePermissions()
  return isItMaster ? <>{children}</> : null
}
