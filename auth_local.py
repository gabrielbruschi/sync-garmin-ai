import getpass
from garminconnect import Garmin

TOKEN_DIR = "./garmin_tokens"

email = input("Email Garmin Connect: ")
password = getpass.getpass("Senha Garmin Connect: ")


def prompt_mfa():
    return input("Código MFA (se solicitado): ")


client = Garmin(email=email, password=password, prompt_mfa=prompt_mfa)
client.login()
if hasattr(client, "client") and hasattr(client.client, "dump"):
    client.client.dump(TOKEN_DIR)
else:
    client.garth.dump(TOKEN_DIR)
print(f"Tokens salvos com sucesso em {TOKEN_DIR}")
