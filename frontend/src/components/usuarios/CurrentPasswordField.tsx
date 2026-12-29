import { Input } from '../ui/input'

interface CurrentPasswordFieldProps {
  value: string
  onChange: (value: string) => void
}

export function CurrentPasswordField({
  value,
  onChange,
}: CurrentPasswordFieldProps) {
  return (
    <div>
      <label
        htmlFor="current_password"
        className="mb-1 block text-sm font-medium text-gray-700"
      >
        Contraseña actual
      </label>
      <Input
        id="current_password"
        type="password"
        autoComplete="current-password"
        value={value}
        onChange={e => onChange(e.target.value)}
        placeholder="Requerida para cambiar la contraseña"
        required
      />
    </div>
  )
}
