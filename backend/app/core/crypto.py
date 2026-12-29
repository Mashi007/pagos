"""
Encryption/decryption utility using Fernet (symmetric encryption from cryptography library).
Used to encrypt sensitive values in database (API keys, passwords, etc.).

Key management:
- ENCRYPTION_KEY is loaded from settings.ENCRYPTION_KEY environment variable
- If not set, a key is derived from SECRET_KEY so values are never stored in plain text
- Key format: base64-encoded 32-byte value as Fernet key
"""

import base64
import hashlib
import hmac
from typing import Optional
from cryptography.fernet import Fernet, InvalidToken, MultiFernet
import logging

logger = logging.getLogger(__name__)

def _derived_key(secret: str) -> bytes:
    digest = hmac.new(secret.encode("utf-8"), b"pagos-encryption-key-v1", hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest)


class EncryptionManager:
    """Manages encryption/decryption of sensitive values."""
    
    _cipher: Optional[MultiFernet] = None
    _key_str: Optional[str] = None
    
    @classmethod
    def _init_cipher(cls) -> None:
        """Initialize cipher on first use."""
        if cls._cipher is not None:
            return
        
        from app.core.config import settings
        
        key_str = getattr(settings, 'ENCRYPTION_KEY', None)
        derived = Fernet(_derived_key(settings.SECRET_KEY))
        if not key_str:
            logger.info("ENCRYPTION_KEY not set; using key derived from SECRET_KEY.")
            cls._cipher = MultiFernet([derived])
            return
        
        try:
            # Verify it's a valid Fernet key. The derived key stays readable for
            # values stored before ENCRYPTION_KEY was configured.
            primary = Fernet(key_str.encode() if isinstance(key_str, str) else key_str)
            cls._cipher = MultiFernet([primary, derived])
            cls._key_str = key_str
        except Exception as e:
            logger.error("Invalid ENCRYPTION_KEY format: %s", e)
            raise ValueError(f"ENCRYPTION_KEY format invalid: {e}")
    
    @classmethod
    def encrypt(cls, value: str) -> bytes:
        """
        Encrypt a string value using Fernet.
        
        Args:
            value: Plain text string to encrypt
            
        Returns:
            Encrypted bytes
            
        Raises:
            ValueError: If ENCRYPTION_KEY not configured
        """
        cls._init_cipher()
        if not cls._cipher:
            raise ValueError("Encryption not initialized")
        
        value_bytes = value.encode('utf-8') if isinstance(value, str) else value
        encrypted = cls._cipher.encrypt(value_bytes)
        return encrypted
    
    @classmethod
    def decrypt(cls, encrypted: bytes) -> str:
        """
        Decrypt an encrypted value back to string.
        
        Args:
            encrypted: Encrypted bytes (from encrypt() or stored in DB)
            
        Returns:
            Decrypted string
            
        Raises:
            ValueError: If decryption fails or ENCRYPTION_KEY not configured
        """
        cls._init_cipher()
        if not cls._cipher:
            raise ValueError("Encryption not initialized")
        
        if isinstance(encrypted, str):
            encrypted = encrypted.encode('utf-8')
        
        try:
            decrypted = cls._cipher.decrypt(encrypted)
            return decrypted.decode('utf-8')
        except InvalidToken as e:
            logger.error("Decryption failed - invalid token or wrong key: %s", e)
            raise ValueError(f"Decryption failed: {e}")
        except Exception as e:
            logger.error("Decryption error: %s", e)
            raise ValueError(f"Decryption error: {e}")
    
    @classmethod
    def generate_key(cls) -> str:
        """
        Generate a new Fernet key for configuration.
        Call this once and store the result in .env as ENCRYPTION_KEY.
        
        Returns:
            Base64-encoded Fernet key
        """
        key = Fernet.generate_key()
        return key.decode('utf-8')


# Convenience functions
def encrypt_value(value: str) -> bytes:
    """Encrypt a string value."""
    return EncryptionManager.encrypt(value)


def decrypt_value(encrypted: bytes) -> str:
    """Decrypt a value."""
    return EncryptionManager.decrypt(encrypted)


def generate_encryption_key() -> str:
    """Generate a new encryption key for .env."""
    return EncryptionManager.generate_key()
