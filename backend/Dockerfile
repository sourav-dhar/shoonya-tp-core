FROM python:3.7

WORKDIR /usr/src/backend

ENV PYTHONDONTWRITEBYTECODE 1
ENV PYTHONUNBUFFERED 1

RUN pip install --upgrade pip
COPY ./deploy/requirements.txt /usr/src/backend/requirements.txt
RUN pip install --default-timeout=200 -r requirements.txt
COPY ./deploy/requirements-security.txt /usr/src/backend/requirements-security.txt
RUN pip install --default-timeout=200 -r requirements-security.txt

# Ship the nltk tokenizer in the image so starting a container never needs the network.
RUN python -c "import nltk; nltk.download('punkt', download_dir='/usr/share/nltk_data'); nltk.data.find('tokenizers/punkt')"

COPY ./entrypoint.sh /usr/src/backend/entrypoint.sh

COPY . /usr/src/backend/

RUN ["chmod", "+x", "/usr/src/backend/entrypoint.sh"]

ENTRYPOINT ["sh", "/usr/src/backend/entrypoint.sh"]