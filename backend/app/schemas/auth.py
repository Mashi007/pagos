"""
Schemas para autenticación
"""
from typing import Optional
from pydantic import BaseModel, EmailStr, Field


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=6, description="Mínimo 6 caracteres")
    remember: Optional[bool] = False


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: Optional[int] = None


class UserResponse(BaseModel):
    id: int
    email: str
    nombre: str
    apellido: str = ""
    cargo: Optional[str] = None
    rol: str  # 'admin' | 'manager' | 'operator' | 'viewer'
    is_active: bool
    created_at: str
    updated_at: Optional[str] = None
    last_login: Optional[str] = None


class LoginResponse(BaseModel):
    access_token: str
    # Solo viaja en la cookie HttpOnly; no se serializa en la respuesta.
    refresh_token: str = Field(exclude=True)
    token_type: str = "bearer"
    expires_in: Optional[int] = None
    user: UserResponse


class LoginChallengeResponse(BaseModel):
    requiere_codigo: bool = True
    desafio: str
    correo: str
    codigo_expira_en: int
    reenviar_en: int


class LoginVerifyRequest(BaseModel):
    desafio: str = Field(..., min_length=10, max_length=200)
    codigo: str = Field(..., min_length=6, max_length=6, pattern=r"^[0-9]{6}$")


class LoginResendRequest(BaseModel):
    desafio: str = Field(..., min_length=10, max_length=200)


class RefreshRequest(BaseModel):
    # Transicion: sesiones abiertas antes de la cookie envian el token en el cuerpo.
    refresh_token: Optional[str] = None


class LogoutRequest(BaseModel):
    refresh_token: Optional[str] = None
