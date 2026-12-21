import {
  createRouter,
  createWebHistory,
  type Router,
  type RouterHistory,
} from "vue-router";

import HomeView from "../views/HomeView.vue";

export function createAppRouter(
  routerHistory: RouterHistory = createWebHistory(),
): Router {
  return createRouter({
    history: routerHistory,
    routes: [
      { path: "/", name: "home", component: HomeView },
      { path: "/:pathMatch(.*)*", redirect: "/" },
    ],
  });
}
