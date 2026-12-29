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
    refresh_token: str
    token_type: str = "bearer"
    expires_in: Optional[int] = None
    user: UserResponse


class RefreshRequest(BaseModel):
    refresh_token: str


class LogoutRequest(BaseModel):
    refresh_token: Optional[str] = None


class ForgotPasswordRequest(BaseModel):
    """Solicitud pública de olvido de contraseña. Se notifica al administrador por correo."""
    email: EmailStr
