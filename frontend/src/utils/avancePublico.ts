/**
 * Guarda el avance de los formularios públicos en sessionStorage, para que una
 * recarga de la página no devuelva al cliente al inicio. Se borra al cerrar la
 * pestaña, al volver al inicio o a los 15 minutos sin cambios.
 */
const VIGENCIA_MS = 15 * 60 * 1000

export function leerAvance<T>(clave: string): Partial<T> | null {
  try {
    const crudo = sessionStorage.getItem(clave)
    if (!crudo) return null
    const { t, datos } = JSON.parse(crudo)
    if (typeof t !== 'number' || Date.now() - t > VIGENCIA_MS) {
      sessionStorage.removeItem(clave)
      return null
    }
    return datos ?? null
  } catch {
    return null
  }
}

/** Devuelve false si no se pudo guardar (almacenamiento lleno o bloqueado). */
export function guardarAvance<T>(clave: string, datos: T): boolean {
  try {
    sessionStorage.setItem(clave, JSON.stringify({ t: Date.now(), datos }))
    return true
  } catch {
    return false
  }
}

export function borrarAvance(clave: string): void {
  try {
    sessionStorage.removeItem(clave)
  } catch {
    /* almacenamiento no disponible */
  }
}
