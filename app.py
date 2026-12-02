from flask import Flask

app = Flask(__name__)


@app.route("/")
def accueil():
    return """
    <!doctype html>
    <html lang="fr">
      <head>
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>Mon site</title>
      </head>
      <body>
        <h1>Bonjour !</h1>
        <p>Mon application web Python fonctionne.</p>
      </body>
    </html>
    """


if __name__ == "__main__":
    app.run(debug=True)