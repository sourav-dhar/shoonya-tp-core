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

# The mount point of the job volume shared with hub-io (docker-compose-linode.yml): Docker gives an empty named volume
# the owner of the mount point of whichever container mounts it first, so both images create it for uid 10001.
RUN install -d -o 10001 -g 10001 -m 750 /var/lib/shoonya-hub

RUN ["chmod", "+x", "/usr/src/backend/entrypoint.sh"]

ENTRYPOINT ["sh", "/usr/src/backend/entrypoint.sh"]