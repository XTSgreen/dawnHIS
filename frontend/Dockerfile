# ============================================================
# Dawn HIS v3.0 前端（edge 网关）多阶段构建
#   Stage 1: node:22-alpine 执行 vue-tsc + vite build
#   Stage 2: nginx:1.27-alpine 静态托管 /usr/share/nginx/html，监听 8080
# 运行期 docker-compose 挂载 deploy/nginx/default.conf；
# 镜像内置一份默认配置，保证容器独立运行也可用。
# ============================================================

FROM node:22-alpine AS builder
WORKDIR /app

COPY package.json ./
RUN npm install --no-audit --no-fund

COPY . .
RUN npm run build

FROM nginx:1.27-alpine

COPY nginx.default.conf /etc/nginx/conf.d/default.conf
COPY --from=builder /app/dist /usr/share/nginx/html

EXPOSE 8080
