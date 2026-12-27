"""Dawn HIS v3.1 可插拔密码抽象层（CryptoProvider）统一导出。"""

from .gm_adapter import (
    ALG_SM4_AEAD, GMTokenSigner, SM2Driver, SM2_HSM_PLUGIN, SM2_SOFTWARE_COMPAT,
    SM3DigestProvider, SM4FieldEncryptor, SoftwareCompatSM2Driver, build_gm_suite,
    get_sm2_driver, hmac_sm3, register_sm2_driver, sm3, sm3_hex, sm4_decrypt_block,
    sm4_encrypt_block, unregister_sm2_driver,
)
from .provider import (
    SUPPORTED_PROFILES, CryptoError, CryptoSuite, DigestProvider, FieldEncryptor,
    KeyRing, TokenSigner, get_crypto_suite,
)
from .standard import (
    ALG_AES_GCM, StandardDigestProvider, StandardFieldEncryptor, StandardTokenSigner,
    build_standard_suite, generate_ed25519_keypair,
)

__all__ = [
    "ALG_AES_GCM", "ALG_SM4_AEAD", "CryptoError", "CryptoSuite", "DigestProvider",
    "FieldEncryptor", "GMTokenSigner", "KeyRing", "SM2Driver", "SM2_HSM_PLUGIN",
    "SM2_SOFTWARE_COMPAT", "SM3DigestProvider", "SM4FieldEncryptor",
    "SUPPORTED_PROFILES", "SoftwareCompatSM2Driver", "StandardDigestProvider",
    "StandardFieldEncryptor", "StandardTokenSigner", "TokenSigner",
    "build_gm_suite", "build_standard_suite", "generate_ed25519_keypair",
    "get_crypto_suite", "get_sm2_driver", "hmac_sm3",
    "register_sm2_driver", "sm3", "sm3_hex", "sm4_decrypt_block",
    "sm4_encrypt_block", "unregister_sm2_driver",
]
