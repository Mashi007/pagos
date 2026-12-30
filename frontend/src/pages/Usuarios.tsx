import { useState, useEffect, useCallback } from 'react'

import {
  Users,
  Plus,
  Search,
  Edit,
  Trash2,
  Shield,
  Mail,
  UserCheck,
  UserX,
  Loader2,
  RefreshCw,
  X,
  Save,
  Eye,
  Copy,
} from 'lucide-react'

import { Card, CardContent, CardHeader, CardTitle } from '../components/ui/card'

import { Button } from '../components/ui/button'

import { ModulePageHeader } from '../components/ui/ModulePageHeader'

import { Input } from '../components/ui/input'

import { Badge } from '../components/ui/badge'

import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '../components/ui/table'

import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '../components/ui/select'

import { PasswordField } from '../components/ui/PasswordField'

import { usePassword } from '../hooks/usePassword'

import { userService, User, UserCreate } from '../services/userService'

import { useSimpleAuth } from '../store/simpleAuthStore'

import { isItMasterEmail } from '../constants/staffEmails'

import { clearAuthStorage } from '../utils/storage'

import { toast } from 'sonner'

import { getErrorMessage, getErrorDetail } from '../types/errors'
import { UserRol } from '../types'

import { logger } from '../utils/logger'

import { BASE_PATH, STAFF_LOGIN_SEARCH } from '../config/env'

export function Usuarios() {
  const { user: currentUser } = useSimpleAuth()

  const [usuarios, setUsuarios] = useState<User[]>([])

  const [loading, setLoading] = useState(true)

  const [error, setError] = useState<string | null>(null)

  const [searchTerm, setSearchTerm] = useState('')

  const [showCreateForm, setShowCreateForm] = useState(false)

  const [editingUsuario, setEditingUsuario] = useState<User | null>(null)

  const puedeVerClave = isItMasterEmail(currentUser?.email)

  const [claveUsuario, setClaveUsuario] = useState<User | null>(null)

  const [claveVigente, setClaveVigente] = useState<string | null>(null)

  const [claveMensaje, setClaveMensaje] = useState<string | null>(null)

  const [claveCargando, setClaveCargando] = useState(false)

  const [isSubmitting, setIsSubmitting] = useState(false)

  const [formData, setFormData] = useState<UserCreate>({
    email: '',

    nombre: '',

    apellido: '',

    rol: 'viewer', // Cambio clave: rol â†' is_admin

    password: '',

    cargo: 'Usuario', // Valor por defecto para evitar error de NOT NULL

    is_active: true,
  })

  // Hook para validar contraseña

  const { validatePassword } = usePassword()

  // Cargar usuarios al montar el componente

  useEffect(() => {
    cargarUsuarios()
  }, [])

  // Cerrar modal con tecla Escape

  useEffect(() => {
    if (!showCreateForm) return

    const handleEscape = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        handleCloseForm()
      }
    }

    document.addEventListener('keydown', handleEscape)

    // Prevenir scroll del body cuando el modal está abierto

    document.body.style.overflow = 'hidden'

    return () => {
      document.removeEventListener('keydown', handleEscape)

      document.body.style.overflow = 'unset'
    }

    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [showCreateForm])

  const cargarUsuarios = async () => {
    try {
      setLoading(true)

      setError(null)

      logger.debug('Actualizando usuarios', { endpoint: '/api/v1/usuarios' })

      const response = await userService.listarUsuarios(1, 100, true)

      logger.debug('Respuesta API recibida', {
        total: response.total,

        itemsCount: response.items?.length || 0,
      })

      if (response.items && Array.isArray(response.items)) {
        setUsuarios(response.items.filter(usuario => usuario.is_active))

        logger.debug('Usuarios cargados exitosamente', {
          count: response.items.length,
        })
      } else {
        logger.warn('Respuesta sin items válidos', { response })

        setUsuarios([])
      }
    } catch (err) {
      logger.apiError('/api/v1/usuarios', err, { action: 'cargarUsuarios' })

      setError('Error al cargar usuarios')

      toast.error('Error al cargar usuarios')

      setUsuarios([])
    } finally {
      setLoading(false)
    }
  }

  const handleEliminar = async (id: number) => {
    try {
      // Confirmar eliminación permanente

      const confirmar = window.confirm(
        '¿Está seguro de que quiere eliminar este usuario?\n\n' +
          'Esta acción no se puede deshacer y el usuario desaparecerá de la lista.'
      )

      if (!confirmar) {
        return
      }

      await userService.eliminarUsuario(id)

      setUsuarios(prev => prev.filter(usuario => usuario.id !== id))

      logger.userAction('eliminar_usuario', { userId: id })

      toast.success('Usuario eliminado')

      await cargarUsuarios()
    } catch (err) {
      logger.apiError(`/api/v1/usuarios/${id}`, err, {
        action: 'eliminarUsuario',
        userId: id,
      })

      toast.error(getErrorDetail(err) || 'Error al eliminar usuario')
    }
  }

  const handleToggleActivo = async (usuario: User) => {
    try {
      await userService.toggleActivo(usuario.id, !usuario.is_active)

      logger.userAction('toggle_usuario_activo', {
        userId: usuario.id,

        nuevoEstado: !usuario.is_active,
      })

      toast.success(
        `Usuario ${usuario.is_active ? 'desactivado' : 'activado'} exitosamente`
      )

      cargarUsuarios() // Recargar lista
    } catch (err) {
      logger.apiError(`/api/v1/usuarios/${usuario.id}/toggle`, err, {
        action: 'toggleActivo',

        userId: usuario.id,
      })

      toast.error('Error al cambiar estado del usuario')
    }
  }

  const handleVerClave = async (usuario: User) => {
    if (!puedeVerClave) return

    setClaveUsuario(usuario)
    setClaveVigente(null)
    setClaveMensaje(null)
    setClaveCargando(true)

    try {
      const res = await userService.obtenerClaveVigente(usuario.id)
      if (res.disponible && res.password) {
        setClaveVigente(res.password)
      } else {
        setClaveMensaje(
          res.mensaje ||
            'La clave vigente no está guardada. Asigne una nueva contraseña para poder verla.'
        )
      }
    } catch (err) {
      setClaveMensaje(getErrorMessage(err) || 'No se pudo consultar la clave.')
    } finally {
      setClaveCargando(false)
    }
  }

  const handleCerrarClave = () => {
    setClaveUsuario(null)
    setClaveVigente(null)
    setClaveMensaje(null)
  }

  const handleEdit = (usuario: User) => {
    console.log('[Usuarios] Editando usuario:', {
      id: usuario.id,
      email: usuario.email,
      rol: usuario.rol,
      rolType: typeof usuario.rol,
    })

    setEditingUsuario(usuario)

    setFormData({
      email: usuario.email,
      nombre: usuario.nombre,
      apellido: usuario.apellido,
      rol: (usuario.rol || 'viewer') as UserRol,
      password: '',
      cargo: usuario.cargo || '',
      is_active: usuario.is_active,
    })

    console.log('[Usuarios] FormData establecido con rol:', usuario.rol)

    setShowCreateForm(true)
  }

  // Validación del formulario

  const isFormValid = () => {
    if (!formData.email || !formData.nombre || !formData.apellido) {
      return false
    }

    // Si estamos creando un nuevo usuario, la contraseña es obligatoria

    if (!editingUsuario && !formData.password) {
      return false
    }

    // Si hay una contraseña (ya sea en creación o actualización), debe cumplir todos los requisitos

    if (formData.password && formData.password.trim() !== '') {
      const passwordValidation = validatePassword(formData.password)

      if (!passwordValidation.isValid) {
        return false
      }
    }

    return true
  }

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()

    // Validar formulario antes de enviar

    if (!isFormValid()) {
      toast.error(
        'Por favor completa todos los campos requeridos y asegúrate de que la contraseña cumpla con todos los requisitos'
      )

      return
    }

    try {
      setIsSubmitting(true)

      if (editingUsuario) {
        // Actualizar usuario existente - construir UserUpdate correctamente

        // IMPORTANTE: Incluir todos los campos que queremos actualizar, incluso si no cambiaron

        // El backend usa exclude_unset=True, así que necesitamos enviar valores explícitos

        // âœ… CRÍTICO: Siempre incluir is_admin explícitamente, incluso si es False

        const updateData: any = {
          email: formData.email,
          nombre: formData.nombre,
          apellido: formData.apellido,
          rol: formData.rol,
          is_active: formData.is_active,
        }

        console.log('[Usuarios] Enviando actualización con datos:', {
          userId: editingUsuario.id,
          rol: updateData.rol,
          rolType: typeof updateData.rol,
        })

        // âœ… CRÍTICO: Validar que editingUsuario.id existe y es válido

        if (!editingUsuario || !editingUsuario.id) {
          console.error(
            'âŒ [Usuarios] ERROR: editingUsuario o editingUsuario.id es inválido:',
            editingUsuario
          )

          toast.error('Error: Usuario a editar no válido')

          return
        }

        // âœ… CRÍTICO: Logging detallado del usuario que se está actualizando

        console.log('ðŸ"¤ [Usuarios] Enviando actualización:', {
          userId: editingUsuario.id,

          email: editingUsuario.email,

          nombre: editingUsuario.nombre,

          apellido: editingUsuario.apellido,
        })

        // Incluir cargo del formulario (valor que el usuario está editando)

        // Si el cargo está vacío o solo tiene espacios, enviar null para limpiar el campo

        if (formData.cargo && formData.cargo.trim() !== '') {
          updateData.cargo = formData.cargo.trim()
        } else {
          // Si está vacío, enviar null para que se limpie en la BD

          updateData.cargo = null
        }

        // Incluir password solo si se proporcionó uno nuevo (no vacío)

        // Si está vacío, NO lo incluimos para que el backend no intente actualizarlo

        const passwordChanged =
          formData.password && formData.password.trim() !== ''

        if (passwordChanged) {
          updateData.password = formData.password.trim()
        }

        const updatedUser = await userService.actualizarUsuario(
          editingUsuario.id,
          updateData
        )

        // âœ… Si se cambió la contraseña del usuario actual, forzar logout y redirigir al login

        if (
          passwordChanged &&
          currentUser &&
          editingUsuario.id === currentUser.id
        ) {
          toast.success(
            'Contraseña cambiada exitosamente. Debes volver a iniciar sesión.'
          )

          // Limpiar sesión y redirigir al login

          clearAuthStorage()

          setTimeout(() => {
            window.location.href =
              `${BASE_PATH}/login${STAFF_LOGIN_SEARCH}`.replace(/\/+/g, '/')
          }, 1000)
        } else {
          toast.success('Usuario actualizado exitosamente')

          // Actualizar lista en local para evitar GET extra que podría 401 y redirigir al login

          setUsuarios(prev =>
            prev.map(u => (u.id === editingUsuario.id ? updatedUser : u))
          )
        }
      } else {
        // Crear nuevo usuario

        const createData: any = {
          email: formData.email,

          nombre: formData.nombre,

          apellido: formData.apellido,

          rol: formData.rol,

          is_active: formData.is_active,

          password: formData.password,
        }

        // Incluir cargo solo si tiene valor (no vacío)

        if (formData.cargo && formData.cargo.trim() !== '') {
          createData.cargo = formData.cargo.trim()
        }

        // Si está vacío, no incluirlo (será null en la BD)

        const newUser = await userService.crearUsuario(createData)

        toast.success('Usuario creado exitosamente')

        // Añadir a la lista en local para evitar GET extra que podría 401 y redirigir al login

        setUsuarios(prev => [...prev, newUser])
      }

      setShowCreateForm(false)

      setEditingUsuario(null)

      resetForm()

      logger.userAction(
        editingUsuario ? 'actualizar_usuario' : 'crear_usuario',
        {
          userId: editingUsuario?.id,

          email: formData.email,
        }
      )
    } catch (err: unknown) {
      logger.apiError('/api/v1/usuarios', err, {
        action: editingUsuario ? 'actualizarUsuario' : 'crearUsuario',

        editing: !!editingUsuario,
      })

      const errorMessage = getErrorMessage(err)

      const detail = getErrorDetail(err)

      toast.error(detail || errorMessage || 'Error al guardar usuario')
    } finally {
      setIsSubmitting(false)
    }
  }

  const resetForm = () => {
    setFormData({
      email: '',

      nombre: '',

      apellido: '',

      rol: 'viewer', // Cambio clave: rol â†' is_admin

      password: '',

      cargo: 'Usuario', // Valor por defecto

      is_active: true,
    })
  }

  const handleCloseForm = () => {
    setShowCreateForm(false)

    setEditingUsuario(null)

    resetForm()
  }

  // Filtrar usuarios por término de búsqueda

  const usuariosFiltrados = usuarios.filter(
    usuario =>
      (usuario.nombre &&
        usuario.nombre.toLowerCase().includes(searchTerm.toLowerCase())) ||
      (usuario.apellido &&
        usuario.apellido.toLowerCase().includes(searchTerm.toLowerCase())) ||
      (usuario.email &&
        usuario.email.toLowerCase().includes(searchTerm.toLowerCase()))
  )

  const getRoleBadgeColor = (rol: string) => {
    switch (rol) {
      case 'admin':
        return 'bg-red-600'
      case 'manager':
        return 'bg-purple-600'
      case 'operator':
        return 'bg-blue-600'
      default:
        return 'bg-gray-500'
    }
  }

  return (
    <div className="space-y-6">
      {/* Header */}

      <ModulePageHeader
        icon={Users}
        title="Usuarios del Sistema"
        description="Gestión de usuarios y control de acceso"
        actions={
          <div className="flex flex-wrap gap-2">
            <Button
              variant="outline"
              onClick={cargarUsuarios}
              disabled={loading}
              className="flex items-center gap-2"
            >
              <RefreshCw
                className={`h-4 w-4 ${loading ? 'animate-spin' : ''}`}
              />
              Actualizar
            </Button>

            <Button onClick={() => setShowCreateForm(true)}>
              <Plus className="mr-2 h-4 w-4" />
              Nuevo Usuario
            </Button>
          </div>
        }
      />

      {/* Stats Dashboard */}

      {(() => {
        const total = usuarios.length
        const activos = usuarios.filter(u => u.is_active).length
        const inactivos = total - activos
        const pctActivos =
          total > 0 ? ((activos / total) * 100).toFixed(1) : '0.0'
        const porRol = {
          admin: usuarios.filter(u => u.rol === 'admin').length,
          manager: usuarios.filter(u => u.rol === 'manager').length,
          operator: usuarios.filter(u => u.rol === 'operator').length,
          viewer: usuarios.filter(u => u.rol === 'viewer').length,
        }
        const haceUnMes = new Date()
        haceUnMes.setMonth(haceUnMes.getMonth() - 1)
        const nuevosUltimoMes = usuarios.filter(
          u => new Date(u.created_at) >= haceUnMes
        ).length
        const ultimoLogin = usuarios
          .filter(u => u.last_login)
          .sort(
            (a, b) =>
              new Date(b.last_login!).getTime() -
              new Date(a.last_login!).getTime()
          )[0]

        return (
          <>
            {/* Fila 1: totales */}
            <div className="grid gap-4 md:grid-cols-4">
              <Card>
                <CardContent className="pt-6">
                  <div className="flex items-center justify-between">
                    <div>
                      <p className="text-sm text-gray-500">Total Usuarios</p>
                      <p className="text-2xl font-bold">{total}</p>
                      <p className="mt-1 text-xs text-gray-400">
                        {total > 0 ? `${pctActivos}% activos` : 'Sin usuarios'}
                      </p>
                    </div>
                    <Users className="h-8 w-8 text-blue-600" />
                  </div>
                </CardContent>
              </Card>

              <Card>
                <CardContent className="pt-6">
                  <div className="flex items-center justify-between">
                    <div>
                      <p className="text-sm text-gray-500">Activos</p>
                      <p className="text-2xl font-bold text-green-600">
                        {activos}
                      </p>
                      <p className="mt-1 text-xs text-gray-400">
                        {inactivos > 0
                          ? `${inactivos} inactivo${inactivos > 1 ? 's' : ''}`
                          : 'Todos activos'}
                      </p>
                    </div>
                    <UserCheck className="h-8 w-8 text-green-600" />
                  </div>
                </CardContent>
              </Card>

              <Card>
                <CardContent className="pt-6">
                  <div className="flex items-center justify-between">
                    <div>
                      <p className="text-sm text-gray-500">Administradores</p>
                      <p className="text-2xl font-bold text-red-600">
                        {porRol.admin}
                      </p>
                      <p className="mt-1 text-xs text-gray-400">
                        {porRol.manager > 0
                          ? `${porRol.manager} gerente${porRol.manager > 1 ? 's' : ''}`
                          : 'Acceso total al sistema'}
                      </p>
                    </div>
                    <Shield className="h-8 w-8 text-red-600" />
                  </div>
                </CardContent>
              </Card>

              <Card>
                <CardContent className="pt-6">
                  <div className="flex items-center justify-between">
                    <div>
                      <p className="text-sm text-gray-500">Nuevo este mes</p>
                      <p className="text-2xl font-bold text-blue-600">
                        {nuevosUltimoMes}
                      </p>
                      <p className="mt-1 text-xs text-gray-400">
                        {ultimoLogin
                          ? `Ultimo acceso: ${ultimoLogin.nombre}`
                          : 'Sin accesos recientes'}
                      </p>
                    </div>
                    <Plus className="h-8 w-8 text-blue-600" />
                  </div>
                </CardContent>
              </Card>
            </div>

            {/* Fila 2: distribucion por rol */}
            <div className="grid gap-4 md:grid-cols-4">
              <Card className="border-red-100 bg-red-50/40">
                <CardContent className="pb-4 pt-4">
                  <div className="flex items-center justify-between">
                    <div>
                      <p className="text-xs font-semibold uppercase tracking-wide text-red-500">
                        Admin
                      </p>
                      <p className="text-xl font-bold text-red-700">
                        {porRol.admin}
                      </p>
                      <p className="text-xs text-red-400">Acceso total</p>
                    </div>
                    <div className="flex h-10 w-10 items-center justify-center rounded-full bg-red-100">
                      <Shield className="h-5 w-5 text-red-600" />
                    </div>
                  </div>
                  <div className="mt-2 h-1.5 w-full rounded-full bg-red-100">
                    <div
                      className="h-1.5 rounded-full bg-red-500"
                      style={{
                        width:
                          total > 0 ? `${(porRol.admin / total) * 100}%` : '0%',
                      }}
                    />
                  </div>
                </CardContent>
              </Card>

              <Card className="border-purple-100 bg-purple-50/40">
                <CardContent className="pb-4 pt-4">
                  <div className="flex items-center justify-between">
                    <div>
                      <p className="text-xs font-semibold uppercase tracking-wide text-purple-500">
                        Manager
                      </p>
                      <p className="text-xl font-bold text-purple-700">
                        {porRol.manager}
                      </p>
                      <p className="text-xs text-purple-400">
                        Gestion operativa
                      </p>
                    </div>
                    <div className="flex h-10 w-10 items-center justify-center rounded-full bg-purple-100">
                      <UserCheck className="h-5 w-5 text-purple-600" />
                    </div>
                  </div>
                  <div className="mt-2 h-1.5 w-full rounded-full bg-purple-100">
                    <div
                      className="h-1.5 rounded-full bg-purple-500"
                      style={{
                        width:
                          total > 0
                            ? `${(porRol.manager / total) * 100}%`
                            : '0%',
                      }}
                    />
                  </div>
                </CardContent>
              </Card>

              <Card className="border-blue-100 bg-blue-50/40">
                <CardContent className="pb-4 pt-4">
                  <div className="flex items-center justify-between">
                    <div>
                      <p className="text-xs font-semibold uppercase tracking-wide text-blue-500">
                        Operator
                      </p>
                      <p className="text-xl font-bold text-blue-700">
                        {porRol.operator}
                      </p>
                      <p className="text-xs text-blue-400">
                        Operaciones basicas
                      </p>
                    </div>
                    <div className="flex h-10 w-10 items-center justify-center rounded-full bg-blue-100">
                      <Users className="h-5 w-5 text-blue-600" />
                    </div>
                  </div>
                  <div className="mt-2 h-1.5 w-full rounded-full bg-blue-100">
                    <div
                      className="h-1.5 rounded-full bg-blue-500"
                      style={{
                        width:
                          total > 0
                            ? `${(porRol.operator / total) * 100}%`
                            : '0%',
                      }}
                    />
                  </div>
                </CardContent>
              </Card>

              <Card className="border-gray-100 bg-gray-50/40">
                <CardContent className="pb-4 pt-4">
                  <div className="flex items-center justify-between">
                    <div>
                      <p className="text-xs font-semibold uppercase tracking-wide text-gray-500">
                        Viewer
                      </p>
                      <p className="text-xl font-bold text-gray-700">
                        {porRol.viewer}
                      </p>
                      <p className="text-xs text-gray-400">Solo lectura</p>
                    </div>
                    <div className="flex h-10 w-10 items-center justify-center rounded-full bg-gray-100">
                      <UserX className="h-5 w-5 text-gray-600" />
                    </div>
                  </div>
                  <div className="mt-2 h-1.5 w-full rounded-full bg-gray-200">
                    <div
                      className="h-1.5 rounded-full bg-gray-500"
                      style={{
                        width:
                          total > 0
                            ? `${(porRol.viewer / total) * 100}%`
                            : '0%',
                      }}
                    />
                  </div>
                </CardContent>
              </Card>
            </div>
          </>
        )
      })()}

      {/* Búsqueda */}

      <Card>
        <CardContent className="pt-6">
          <div className="relative">
            <Search className="absolute left-3 top-3 h-4 w-4 text-gray-400" />

            <Input
              placeholder="Buscar usuario por nombre o email..."
              value={searchTerm}
              onChange={e => setSearchTerm(e.target.value)}
              className="pl-10"
            />
          </div>
        </CardContent>
      </Card>

      {/* Tabla */}

      <Card>
        <CardContent className="pt-6">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Usuario</TableHead>

                <TableHead>Email</TableHead>

                <TableHead>Rol</TableHead>

                <TableHead>Cargo</TableHead>

                <TableHead>Último Acceso</TableHead>

                <TableHead>Estado</TableHead>

                <TableHead className="text-right">Acciones</TableHead>
              </TableRow>
            </TableHeader>

            <TableBody>
              {loading ? (
                <TableRow>
                  <TableCell colSpan={7} className="py-8 text-center">
                    <Loader2 className="mx-auto mb-2 h-6 w-6 animate-spin" />

                    <p className="text-gray-500">Cargando usuarios...</p>
                  </TableCell>
                </TableRow>
              ) : error ? (
                <TableRow>
                  <TableCell colSpan={7} className="py-8 text-center">
                    <p className="text-red-500">{error}</p>

                    <Button onClick={cargarUsuarios} className="mt-2">
                      Reintentar
                    </Button>
                  </TableCell>
                </TableRow>
              ) : usuariosFiltrados.length === 0 ? (
                <TableRow>
                  <TableCell colSpan={7} className="py-8 text-center">
                    <p className="text-gray-500">No se encontraron usuarios</p>
                  </TableCell>
                </TableRow>
              ) : (
                usuariosFiltrados.map(usuario => (
                  <TableRow key={usuario.id}>
                    <TableCell>
                      <div className="flex items-center space-x-3">
                        <div className="flex h-8 w-8 items-center justify-center rounded-full bg-primary font-medium text-white">
                          {(usuario.nombre || '?').charAt(0)}
                          {(usuario.apellido || '').charAt(0)}
                        </div>

                        <div>
                          <p className="font-medium">
                            {usuario.nombre} {usuario.apellido}
                          </p>

                          <p className="text-xs text-gray-500">
                            ID: {usuario.id}
                          </p>
                        </div>
                      </div>
                    </TableCell>

                    <TableCell>
                      <div className="flex items-center text-sm">
                        <Mail className="mr-1 h-3 w-3 text-gray-400" />

                        {usuario.email}
                      </div>
                    </TableCell>

                    <TableCell>
                      <Badge
                        className={getRoleBadgeColor(usuario.rol || 'viewer')}
                      >
                        {usuario.rol || 'viewer'}
                      </Badge>
                    </TableCell>

                    <TableCell className="text-sm text-gray-600">
                      {usuario.cargo || 'Sin especificar'}
                    </TableCell>

                    <TableCell className="text-sm text-gray-600">
                      {usuario.last_login
                        ? new Date(usuario.last_login).toLocaleDateString(
                            'es-VE',
                            {
                              year: 'numeric',

                              month: 'short',

                              day: 'numeric',

                              hour: '2-digit',

                              minute: '2-digit',
                            }
                          )
                        : 'Nunca'}
                    </TableCell>

                    <TableCell>
                      {usuario.is_active ? (
                        <Badge className="bg-green-600">Activo</Badge>
                      ) : (
                        <Badge variant="outline">Inactivo</Badge>
                      )}
                    </TableCell>

                    <TableCell className="text-right">
                      <div className="flex items-center justify-end space-x-2">
                        {puedeVerClave && (
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={() => handleVerClave(usuario)}
                            title="Ver clave vigente"
                          >
                            <Eye className="h-4 w-4" />
                          </Button>
                        )}

                        <Button
                          variant="ghost"
                          size="sm"
                          onClick={() => handleEdit(usuario)}
                          title="Editar usuario"
                        >
                          <Edit className="h-4 w-4" />
                        </Button>

                        <Button
                          variant="ghost"
                          size="sm"
                          onClick={() => handleToggleActivo(usuario)}
                          title={usuario.is_active ? 'Desactivar' : 'Activar'}
                        >
                          {usuario.is_active ? (
                            <UserX className="h-4 w-4 text-red-600" />
                          ) : (
                            <UserCheck className="h-4 w-4 text-green-600" />
                          )}
                        </Button>

                        <Button
                          variant="ghost"
                          size="sm"
                          onClick={() => handleEliminar(usuario.id)}
                          title="Eliminar usuario"
                          className="text-red-600 hover:text-red-700"
                        >
                          <Trash2 className="h-4 w-4" />
                        </Button>
                      </div>
                    </TableCell>
                  </TableRow>
                ))
              )}
            </TableBody>
          </Table>
        </CardContent>
      </Card>

      {claveUsuario && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black bg-opacity-50 p-4"
          onClick={handleCerrarClave}
        >
          <div
            className="w-full max-w-md rounded-lg bg-white p-6 shadow-xl"
            onClick={e => e.stopPropagation()}
          >
            <div className="mb-4 flex items-center justify-between">
              <h2 className="text-xl font-bold">Clave vigente</h2>
              <Button
                variant="ghost"
                size="sm"
                onClick={handleCerrarClave}
                className="text-gray-500 hover:text-gray-700"
              >
                <X className="h-4 w-4" />
              </Button>
            </div>

            <p className="text-sm text-gray-600">{claveUsuario.email}</p>

            {claveCargando ? (
              <p className="mt-4 text-sm text-gray-500">Consultando clave...</p>
            ) : claveVigente ? (
              <div className="mt-4 flex items-center gap-2">
                <Input value={claveVigente} readOnly className="font-mono" />
                <Button
                  type="button"
                  variant="outline"
                  onClick={async () => {
                    try {
                      await navigator.clipboard.writeText(claveVigente)
                      toast.success('Clave copiada')
                    } catch {
                      toast.error('No se pudo copiar la clave')
                    }
                  }}
                  title="Copiar clave"
                >
                  <Copy className="h-4 w-4" />
                </Button>
              </div>
            ) : (
              <p className="mt-4 text-sm text-amber-700">{claveMensaje}</p>
            )}
          </div>
        </div>
      )}

      {/* Modal de Crear/Editar Usuario */}

      {showCreateForm && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black bg-opacity-50 p-4"
          onClick={handleCloseForm}
        >
          <div
            className="flex max-h-[90vh] w-full max-w-md flex-col rounded-lg bg-white shadow-xl"
            onClick={e => e.stopPropagation()}
          >
            {/* Header fijo */}

            <div className="flex flex-shrink-0 items-center justify-between border-b border-gray-200 p-6">
              <h2 className="text-xl font-bold">
                {editingUsuario ? 'Editar Usuario' : 'Nuevo Usuario'}
              </h2>

              <Button
                variant="ghost"
                size="sm"
                onClick={handleCloseForm}
                className="text-gray-500 hover:text-gray-700"
              >
                <X className="h-4 w-4" />
              </Button>
            </div>

            {/* Contenido con scroll */}

            <form
              onSubmit={handleSubmit}
              className="flex min-h-0 flex-1 flex-col"
            >
              <div className="flex-1 space-y-4 overflow-y-auto p-6">
                <div>
                  <label
                    htmlFor="email"
                    className="block text-sm font-medium text-gray-700"
                  >
                    Email
                  </label>

                  <Input
                    id="email"
                    type="email"
                    value={formData.email}
                    onChange={e =>
                      setFormData({ ...formData, email: e.target.value })
                    }
                    required
                    className="mt-1"
                  />
                </div>

                <div>
                  <label
                    htmlFor="nombre"
                    className="block text-sm font-medium text-gray-700"
                  >
                    Nombre
                  </label>

                  <Input
                    id="nombre"
                    value={formData.nombre}
                    onChange={e =>
                      setFormData({ ...formData, nombre: e.target.value })
                    }
                    required
                    className="mt-1"
                  />
                </div>

                <div>
                  <label
                    htmlFor="apellido"
                    className="block text-sm font-medium text-gray-700"
                  >
                    Apellido
                  </label>

                  <Input
                    id="apellido"
                    value={formData.apellido}
                    onChange={e =>
                      setFormData({ ...formData, apellido: e.target.value })
                    }
                    required
                    className="mt-1"
                  />
                </div>

                <div>
                  <label
                    htmlFor="rol"
                    className="block text-sm font-medium text-gray-700"
                  >
                    Nivel de usuario
                  </label>

                  <Select
                    value={formData.rol || 'viewer'}
                    onValueChange={(
                      value: 'admin' | 'manager' | 'operator' | 'viewer'
                    ) => setFormData({ ...formData, rol: value })}
                  >
                    <SelectTrigger className="mt-1">
                      <SelectValue />
                    </SelectTrigger>

                    <SelectContent>
                      <SelectItem value="admin">Administrador</SelectItem>
                      <SelectItem value="manager">Gerente</SelectItem>
                      <SelectItem value="operator">Operario</SelectItem>
                      <SelectItem value="viewer">Visualizador</SelectItem>
                    </SelectContent>
                  </Select>
                </div>

                <div>
                  <label
                    htmlFor="cargo"
                    className="block text-sm font-medium text-gray-700"
                  >
                    Cargo
                  </label>

                  <Input
                    id="cargo"
                    value={formData.cargo || ''}
                    onChange={e =>
                      setFormData({ ...formData, cargo: e.target.value })
                    }
                    placeholder="Ej: Gerente, Analista, Supervisor..."
                    className="mt-1"
                  />

                  <p className="mt-1 text-xs text-gray-500">
                    Dejar vacío para "Sin especificar"
                  </p>
                </div>

                <div>
                  <label
                    htmlFor="password"
                    className="block text-sm font-medium text-gray-700"
                  >
                    Contraseña{' '}
                    {editingUsuario && '(dejar vacío para mantener la actual)'}
                  </label>

                  <PasswordField
                    value={formData.password}
                    onChange={password =>
                      setFormData({ ...formData, password })
                    }
                    placeholder={
                      editingUsuario
                        ? 'Nueva contraseña (opcional)'
                        : 'Mínimo 8 caracteres'
                    }
                    required={!editingUsuario}
                    showGenerateButton={true} // âœ… SIEMPRE mostrar botón de generar
                    showCopyButton={true} // âœ… SIEMPRE mostrar botón de copiar
                    className="mt-1"
                  />
                </div>

                <div className="flex items-center space-x-2">
                  <input
                    type="checkbox"
                    id="is_active"
                    checked={formData.is_active}
                    onChange={e =>
                      setFormData({ ...formData, is_active: e.target.checked })
                    }
                    className="rounded"
                  />

                  <label
                    htmlFor="is_active"
                    className="text-sm font-medium text-gray-700"
                  >
                    Usuario activo
                  </label>
                </div>
              </div>

              {/* Footer fijo con botones */}

              <div className="flex flex-shrink-0 justify-end space-x-2 border-t border-gray-200 bg-gray-50 p-6">
                <Button
                  type="button"
                  variant="outline"
                  onClick={handleCloseForm}
                  disabled={isSubmitting}
                >
                  Cancelar
                </Button>

                <Button
                  type="submit"
                  disabled={isSubmitting || !isFormValid()}
                  className="flex items-center gap-2 disabled:cursor-not-allowed disabled:bg-gray-400"
                >
                  {isSubmitting ? (
                    <Loader2 className="h-4 w-4 animate-spin" />
                  ) : (
                    <Save className="h-4 w-4" />
                  )}

                  {editingUsuario ? 'Actualizar' : 'Crear'}
                </Button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  )
}

export default Usuarios
