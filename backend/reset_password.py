
import getpass
from pwdlib import PasswordHash
from accounts.api_dependencies import connect

password = getpass.getpass("Enter your new password: ")

if not 15 <= len(password) <= 128:
    raise ValueError("Password must be between 15 and 128 characters")

password_hash = PasswordHash.recommended().hash(password)

with connect() as connection:
    user = connection.execute(
        """
        UPDATE app_users
        SET password_hash = %s
        WHERE email = %s
        RETURNING email
        """,
        (password_hash, "sreenath@gmail.com")
    ).fetchone()

    if user is None:
        raise ValueError("User not found")

    print("Password updated successfully!")
