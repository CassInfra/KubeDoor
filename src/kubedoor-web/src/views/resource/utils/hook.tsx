// import "./reset.css";
// import dayjs from "dayjs";
import editForm from "../form/index.vue";
import syncFooter from "../form/sync-footer.vue";
import scale from "../scale/index.vue";
import { message } from "@/utils/message";
import {
  addDialog,
  type ButtonProps,
  closeDialog
} from "@/components/ReDialog";
// import headerOperator from "../headerOperator.vue";
import type { FormItemProps } from "../utils/types";
import {
  JVM_PARAMETERS,
  formatJvmBytes,
  getJvmControlPayload,
  getJvmFormValues
} from "./jvm";
import { getRollingUpdatePayload } from "./rolling-update";
import { deviceDetection } from "@pureadmin/utils";
import {
  getEnv,
  getResourceList,
  getNamespace,
  getDeployment,
  addData,
  editData,
  execCapacity,
  execTimeCron,
  rebootResource,
  getMaxDay
} from "@/api/resource";
import { showAddLabel } from "@/api/monit";
import { getAgentNames } from "@/api/istio";
// import { ElMessageBox } from "element-plus";
import { type Ref, h, ref, reactive, onMounted, watch } from "vue";
import { transformI18n } from "@/plugins/i18n";
import { usePermission } from "@/utils/usePermission";

export function useResource(tableRef: Ref, searchStore: any) {
  // 没有权限的操作置灰(按「权限与审批」的配置,后端同样校验)
  const { can } = usePermission();
  const queryForm = reactive({
    namespace: "",
    deployment: "",
    keyword: "",
    env: searchStore.env || ""
  });
  const envList = ref([]);
  const syncEnvList = ref<string[]>([]);
  const namespaceList = ref([]);
  const deploymentList = ref([]);
  const editFormRef = ref();
  const ScaleRef = ref();
  const dataList = ref([]);
  const loading = ref(true);
  const selectedNum = ref(0);
  const searchTimer = ref(null);

  const maxDay = ref("");

  // const isKunlun = ref(true);
  // const envRef = ref();

  const columns: TableColumnList = [
    {
      label: "勾选列", // 如果需要表格多选，此处label必须设置
      type: "selection",
      fixed: "left",
      width: 55,
      reserveSelection: true // 数据刷新后保留选项
    },
    {
      label: transformI18n("resource.column.k8s"),
      prop: "env",
      showOverflowTooltip: true,
      hide: true
    },
    {
      label: transformI18n("resource.column.namespace"),
      prop: "namespace",
      minWidth: 60,
      sortable: true,
      resizable: true,
      showOverflowTooltip: true
    },
    {
      label: transformI18n("resource.column.deployment"),
      prop: "deployment",
      minWidth: 120,
      sortable: true,
      resizable: true,
      showOverflowTooltip: true
    },
    {
      label: transformI18n("resource.column.podCountInit"),
      width: 100,
      prop: "pod_count_init",
      hide: true,
      align: "center",
      sortable: true
    },
    {
      label: transformI18n("resource.column.podCount"),
      prop: "pod_count",
      sortable: true,
      align: "center",
      headerRenderer: () => {
        return h("span", { style: { color: "red" } }, [
          h("span", {}, transformI18n("resource.column.podCount"))
        ]);
      },
      cellRenderer: ({ row }) => {
        return h("span", { style: { color: "red" } }, [
          h("span", {}, row.pod_count)
        ]);
      }
    },
    {
      label: transformI18n("resource.column.podCountAi"),
      prop: "pod_count_ai",
      sortable: true,
      align: "center",
      hide: true
    },
    {
      label: transformI18n("resource.column.podCountManual"),
      prop: "pod_count_manual",
      align: "center",
      sortable: true
    },
    {
      label: transformI18n("resource.column.p95PodCpuPct"),
      prop: "p95_pod_cpu_pct",
      align: "center",
      sortable: true,
      headerRenderer: () => {
        return h("span", { style: { color: "red" } }, [
          h("span", {}, transformI18n("resource.column.p95PodCpuPct"))
        ]);
      },
      cellRenderer: ({ row }) => {
        return h("span", { style: { color: "red" } }, [
          h("span", {}, row.p95_pod_cpu_pct.toFixed(2) + "%")
        ]);
      }
    },
    {
      label: transformI18n("resource.column.podQps"),
      prop: "pod_qps",
      align: "center",
      sortable: true,
      hide: true,
      formatter: ({ pod_qps }) => (pod_qps ? pod_qps.toFixed(2) : 0)
    },
    {
      label: transformI18n("resource.column.podQpsAi"),
      prop: "pod_qps_ai",
      align: "center",
      hide: true,
      sortable: true,
      formatter: ({ pod_qps_ai }) => (pod_qps_ai ? pod_qps_ai.toFixed(2) : 0)
    },
    {
      label: transformI18n("resource.column.podLoadAi"),
      prop: "pod_load_ai",
      align: "center",
      hide: true,
      sortable: true
    },
    {
      label: transformI18n("resource.column.podG1gcQps"),
      prop: "pod_g1gc_qps",
      align: "center",
      hide: true,
      sortable: true,
      formatter: ({ pod_g1gc_qps }) =>
        pod_g1gc_qps ? pod_g1gc_qps.toFixed(2) : 0
    },
    {
      label: transformI18n("resource.column.requestCpuM"),
      prop: "request_cpu_m",
      align: "center",
      sortable: true,
      headerRenderer: () => {
        return h("span", { style: { color: "red" } }, [
          h("span", {}, transformI18n("resource.column.requestCpuM"))
        ]);
      },
      cellRenderer: ({ row }) => {
        return h("span", { style: { color: "red" } }, [
          h("span", {}, row.request_cpu_m)
        ]);
      }
    },
    {
      label: transformI18n("resource.column.limitCpuM"),
      prop: "limit_cpu_m",
      align: "center",
      sortable: true
    },
    {
      label: transformI18n("resource.column.p95PodMemPct"),
      prop: "p95_pod_mem_pct",
      align: "center",
      sortable: true,
      headerRenderer: () => {
        return h("span", { style: { color: "red" } }, [
          h("span", {}, transformI18n("resource.column.p95PodMemPct"))
        ]);
      },
      cellRenderer: ({ row }) => {
        return h("span", { style: { color: "red" } }, [
          h("span", {}, row.p95_pod_mem_pct.toFixed(2) + "%")
        ]);
      }
    },
    {
      label: transformI18n("resource.column.requestMemMb"),
      prop: "request_mem_mb",
      align: "center",
      sortable: true,
      headerRenderer: () => {
        return h("span", { style: { color: "red" } }, [
          h("span", {}, transformI18n("resource.column.requestMemMb"))
        ]);
      },
      cellRenderer: ({ row }) => {
        return h("span", { style: { color: "red" } }, [
          h("span", {}, row.request_mem_mb)
        ]);
      }
    },
    {
      label: transformI18n("resource.column.podG1gcQpsAi"),
      prop: "pod_g1gc_qps_ai",
      align: "center",
      hide: true,
      sortable: true
    },
    {
      label: transformI18n("resource.column.podMemSavedMb"),
      prop: "pod_mem_saved_mb",
      align: "center",
      hide: true,
      sortable: true
    },
    {
      label: transformI18n("resource.column.limitMemMb"),
      prop: "limit_mem_mb",
      align: "center",
      sortable: true
    },
    {
      label: transformI18n("resource.column.maxSurge"),
      prop: "max_surge",
      align: "center",
      sortable: true,
      formatter: ({ max_surge }) => max_surge ?? "-"
    },
    {
      label: transformI18n("resource.column.maxUnavailable"),
      prop: "max_unavailable",
      align: "center",
      sortable: true,
      formatter: ({ max_unavailable }) => max_unavailable ?? "-"
    },
    ...[
      { prop: "p95_pod_heap_pct", label: "resource.column.p95PodHeapPct" },
      { prop: "p95_pod_g1e_pct", label: "resource.column.p95PodG1EPct" }
    ].map<TableColumnList[number]>(({ prop, label }) => ({
      label: transformI18n(label),
      prop,
      align: "center",
      sortable: true,
      minWidth: 140,
      headerRenderer: () =>
        h("span", { style: { color: "red" } }, transformI18n(label)),
      cellRenderer: ({ row }) => {
        const rawValue = row[prop];
        const value = Number(rawValue);
        const display =
          rawValue != null &&
          rawValue !== "" &&
          Number.isFinite(value) &&
          value >= 0
            ? `${value.toFixed(2)}%`
            : "-";
        return h("span", { style: { color: "red" } }, display);
      }
    })),
    ...JVM_PARAMETERS.map<TableColumnList[number]>(({ key, label, unit }) => ({
      label,
      prop: key,
      align: "center" as const,
      sortable: true,
      minWidth: label === "MaxMeta" ? 120 : 100,
      headerRenderer: () => h("span", { style: { color: "#409eff" } }, label),
      cellRenderer: ({ row }) =>
        h(
          "span",
          { style: { color: "#409eff" } },
          formatJvmBytes(row[key], unit)
        )
    })),
    {
      label: transformI18n("resource.column.update"),
      prop: "update",
      align: "center",
      hide: true,
      sortable: true
    },
    {
      label: transformI18n("resource.column.updateAi"),
      prop: "update_ai",
      align: "center",
      hide: true
    },
    {
      label: transformI18n("resource.column.operation"),
      // headerRenderer: () =>
      //   h(headerOperator, {
      //     ref: envRef,
      //     props: { isKunlun: isKunlun.value },
      //     style: { textAlign: "center" }
      //   }),
      fixed: "right",
      minWidth: 245,
      align: "center",
      slot: "operation"
    }
  ];

  /** 取该集群的命名空间和最近最大资源使用日(两者互不依赖,同时请求) */
  async function loadEnvMeta(val: string) {
    const [namespaceRes, maxDayRes] = await Promise.all([
      getNamespace(val),
      getMaxDay(val)
    ]);
    namespaceList.value = namespaceRes.data;
    maxDay.value = maxDayRes.data[0];
  }

  async function onEnvChange(val: string) {
    console.log(val);
    searchStore.setEnv(val);
    await loadEnvMeta(val);
    // 列表不依赖最大资源使用日,但要等命名空间、Deployment 筛选清空后再查;
    // 「新增」保存后会紧接着改命名空间,清空的时机保持在拿到命名空间之后
    queryForm.namespace = "";
    queryForm.deployment = "";
    deploymentList.value = [];
    onSearch();
  }

  async function onNamespaceChange(val: string) {
    if (val && queryForm.env) {
      const { data } = await getDeployment(queryForm.env, val);
      deploymentList.value = data;
      queryForm.deployment = "";
      onSearch();
    } else {
      deploymentList.value = [];
    }
  }

  async function onDeploymentChange() {
    onSearch();
  }

  function onKeywordChange() {
    if (searchTimer.value) {
      clearTimeout(searchTimer.value);
    }
    searchTimer.value = setTimeout(() => {
      onSearch();
    }, 300);
  }

  async function onSearch() {
    loading.value = true;
    try {
      const { data, meta } = await getResourceList(queryForm);
      dataList.value = data.map((item, rowIndex) => {
        let obj: any = {};
        for (let index = 0; index < meta.length; index++) {
          const key = meta[index].name;
          obj[key] = item[index];
        }
        // 为每行创建唯一标识符
        obj.row_id = `${obj.env || ""}_${obj.namespace || ""}_${obj.deployment || ""}_${rowIndex}`;
        return obj;
      });
    } finally {
      // 请求失败也要结束加载状态
      loading.value = false;
    }
  }

  function resetForm() {
    queryForm.namespace = "";
    queryForm.deployment = "";
    queryForm.keyword = "";
    queryForm.env = searchStore.env || "";
    deploymentList.value = [];
    onSearch();
  }

  function getSyncPayload(form: FormItemProps) {
    if (!form.sync_enabled) return {};
    const targetEnv = String(form.sync_env || "").trim();
    if (!targetEnv || targetEnv === form.env) {
      throw new Error(transformI18n("resource.rules.syncTarget"));
    }
    return { sync_env: targetEnv };
  }

  function showSaveResult(result: any, successKey: string, showSuccess = true) {
    if (result?.sync_env) {
      if (result.sync_target_found === false) {
        message(transformI18n("resource.message.syncTargetMissing"), {
          type: "warning"
        });
      } else if (Number(result.sync_updated) > 0) {
        message(transformI18n("resource.message.syncSuccess"), {
          type: "success"
        });
      } else {
        message(transformI18n("resource.message.syncNotUpdated"), {
          type: "warning"
        });
      }
    }
    if (showSuccess) message(transformI18n(successKey), { type: "success" });
  }

  const editDialogSubmit = (options, row, isSubmit: boolean) => {
    return new Promise<boolean>(resolve => {
      const FormRef = editFormRef.value.getRef();
      const curData = options.props.formInline as FormItemProps;

      FormRef.validate(async valid => {
        if (valid) {
          let jvmValues: ReturnType<typeof getJvmControlPayload>;
          let syncValues: { sync_env?: string };
          try {
            jvmValues = getJvmControlPayload(curData);
            syncValues = getSyncPayload(curData);
          } catch (error) {
            message(error instanceof Error ? error.message : "JVM 参数无效", {
              type: "error"
            });
            resolve(false);
            return;
          }
          if (row?.namespace) {
            // 修改
            editData({
              env: curData.env,
              namespace: curData.namespace,
              deployment: curData.deployment,
              pod_count_manual: curData.pod_count_manual,
              // 编辑时需求值不改源服务，仅供后端补写目标环境的空值。
              request_cpu_m: curData.request_cpu_m,
              request_mem_mb: curData.request_mem_mb,
              limit_cpu_m: curData.limit_cpu_m,
              limit_mem_mb: curData.limit_mem_mb,
              ...getRollingUpdatePayload(curData),
              ...jvmValues,
              ...syncValues
            })
              .then(res => {
                console.log(res);
                showSaveResult(res, "resource.message.editSuccess", isSubmit);
                onSearch();
                resolve(true);
              })
              .catch(error => {
                isSubmit &&
                  message(transformI18n("resource.message.editFailed"), {
                    type: "error"
                  });
                console.error(error);
                resolve(false);
              });
          } else {
            // 新增
            addData({
              env: curData.env,
              namespace: curData.namespace,
              deployment: curData.deployment,
              pod_count_manual: curData.pod_count_manual,
              limit_cpu_m: curData.limit_cpu_m,
              limit_mem_mb: curData.limit_mem_mb,
              request_cpu_m: curData.request_cpu_m,
              request_mem_mb: curData.request_mem_mb,
              ...getRollingUpdatePayload(curData),
              ...jvmValues,
              ...syncValues
            })
              .then(async res => {
                console.log(res);
                showSaveResult(res, "resource.message.createSuccess");
                let envRes = await getEnv();
                envList.value = envRes.data;
                queryForm.env = curData.env;
                onEnvChange(curData.env);
                queryForm.namespace = curData.namespace;
                resolve(true);
              })
              .catch(error => {
                message(transformI18n("resource.message.createFailed"), {
                  type: "error"
                });
                console.error(error);
                resolve(false);
              });
          }
        } else {
          resolve(false);
        }
      });
    });
  };

  function openDialog(title = "新增", row?: FormItemProps) {
    // 修改时可以打开查看,没有「资源管控」权限的保存按钮置灰;扩缩容、重启立即或定时有一个有权限即可
    const env = row?.env || queryForm.env;
    const canSave = can("control.edit", env);
    let footerButtons = [
      {
        label: transformI18n("resource.operation.saveAndScale"),
        type: "primary",
        disabled:
          !canSave ||
          (!can("workload.scale", env) && !can("workload.schedule", env)),
        btnClick: async ({ dialog: { options, index } }) => {
          if (!(await editDialogSubmit(options, row, false))) return;
          const curData = options.props.formInline as FormItemProps;
          await onChangeCapacity(curData);
          closeDialog(options, index);
        }
      },
      {
        label: transformI18n("resource.operation.saveAndReboot"),
        type: "primary",
        disabled:
          !canSave ||
          (!can("workload.restart", env) && !can("workload.schedule", env)),
        btnClick: async ({ dialog: { options, index } }) => {
          if (!(await editDialogSubmit(options, row, false))) return;
          await onReboot(row);
          closeDialog(options, index);
        }
      },
      {
        label: transformI18n("buttons.pureSave"),
        type: "primary",
        disabled: !canSave,
        btnClick: async ({ dialog: { options, index } }) => {
          if (!(await editDialogSubmit(options, row, true))) return;
          onSearch();
          closeDialog(options, index);
        }
      },
      {
        label: transformI18n("buttons.pureCancel"),
        btnClick: ({ dialog: { options, index } }) => {
          closeDialog(options, index);
        }
      }
    ] as ButtonProps[];
    const editProps = {
      formInline: {
        env: row?.env || queryForm.env,
        namespace: row?.namespace || "",
        deployment: row?.deployment || "",
        pod_count_manual:
          row?.pod_count_manual !== undefined ? row?.pod_count_manual : "",
        pod_count_ai: row?.pod_count_ai !== undefined ? row?.pod_count_ai : "",
        limit_cpu_m: row?.limit_cpu_m !== undefined ? row?.limit_cpu_m : "",
        limit_mem_mb: row?.limit_mem_mb !== undefined ? row?.limit_mem_mb : "",
        max_surge: row?.max_surge ?? "",
        max_unavailable: row?.max_unavailable ?? "",
        request_mem_mb:
          row?.request_mem_mb !== undefined ? row?.request_mem_mb : "",
        request_cpu_m:
          row?.request_cpu_m !== undefined ? row?.request_cpu_m : "",
        sync_enabled: false,
        sync_env: "",
        pod_count: row?.pod_count !== undefined ? row?.pod_count : "",
        // 最近一次采集时间，判断「指定Pod」能否设为 -1（手动新增未采集的服务为空）
        update: row?.update || "",
        ...getJvmFormValues(row)
      },
      namespace: namespaceList.value,
      envList: envList.value,
      isEdit: row?.namespace ? true : false
    };
    addDialog({
      title: `${title == "新增" ? transformI18n("resource.add") : transformI18n("resource.edit")}`,
      props: editProps,
      width: "min(860px, 94vw)",
      draggable: true,
      fullscreen: deviceDetection(),
      closeOnClickModal: false,
      contentRenderer: () => h(editForm, { ref: editFormRef, ...editProps }),
      footerPrefixRenderer: () =>
        h(syncFooter, {
          formInline: editProps.formInline,
          syncEnvList: syncEnvList.value
        }),
      footerButtons: title == "新增" ? footerButtons.slice(2, 4) : footerButtons
      // beforeSure: (done, { options }) => {
      //   const FormRef = editFormRef.value.getRef();
      //   const curData = options.props.formInline as FormItemProps;

      //   FormRef.validate(async valid => {
      //     if (valid) {
      //       if (row?.namespace) {
      //         // 修改
      //         editData({
      //           namespace: curData.namespace,
      //           deployment: curData.deployment,
      //           pod_count_manual: curData.pod_count_manual,
      //           limit_cpu_m: curData.limit_cpu_m,
      //           limit_mem_mb: curData.limit_mem_mb
      //         })
      //           .then(res => {
      //             console.log(1111, res);
      //             message(transformI18n("resource.message.editSuccess"), {
      //               type: "success"
      //             });
      //             onSearch();
      //             done();
      //           })
      //           .catch(error => {
      //             message(transformI18n("resource.message.editFailed"), {
      //               type: "error"
      //             });
      //             console.error(error);
      //           });
      //       } else {
      //         // 新增
      //         addData({
      //           env: curData.env,
      //           namespace: curData.namespace,
      //           deployment: curData.deployment,
      //           pod_count_manual: curData.pod_count_manual,
      //           limit_cpu_m: curData.limit_cpu_m,
      //           limit_mem_mb: curData.limit_mem_mb,
      //           request_cpu_m: curData.request_cpu_m,
      //           request_mem_mb: curData.request_mem_mb
      //         })
      //           .then(async res => {
      //             console.log(res);
      //             message(transformI18n("resource.message.createSuccess"), {
      //               type: "success"
      //             });
      //             onSearch();
      //             done();
      //           })
      //           .catch(error => {
      //             message(transformI18n("resource.message.createFailed"), {
      //               type: "error"
      //             });
      //             console.error(error);
      //           });
      //       }
      //     }
      //   });
      // }
    });
  }

  function onChangeCapacity(row: any) {
    return new Promise(async resolve => {
      let currentEnv = "";
      const rowArr = row
        ? [row]
        : tableRef.value.getTableRef().getSelectionRows();
      const params = [];
      const content = rowArr
        .map(row => {
          let podCount = row.pod_count_manual;
          if (podCount === -1) {
            podCount = row.pod_count_ai;
            if (podCount === -1) {
              podCount = row.pod_count;
            }
          }
          const item = {
            namespace: row.namespace,
            deployment_name: row.deployment,
            num: Number(podCount)
          };
          params.push(item);
          currentEnv = row.env;
          return (
            `<div>` +
            `<strong style='margin-right: 5px;'>Env: </strong><i><span style='color: red;'>${row.env}</span></i>&nbsp;&nbsp;` +
            `<strong style='margin-right: 5px;'>Namespace: </strong><i><span style='color: red;'>${row.namespace}</span></i>&nbsp;&nbsp;` +
            `<strong style='margin-right: 5px;'>Deployment: </strong><i><span style='color: red;'>${row.deployment}</span></i>&nbsp;&nbsp;` +
            `<strong style='margin-right: 5px;'>Pod数量: </strong><i><span style='color: red;'>${podCount}</span></i>` +
            `</div>`
          );
        })
        .join("<br>");

      let showAddLabelRes = -1;

      if (row) {
        const res = await showAddLabel(row.env, row.namespace);
        showAddLabelRes = res.data.length;
      }

      const scaleProps = {
        isScale: true,
        content,
        showInterval: params.length > 1, // 是否显示间隔.
        showAddLabel: showAddLabelRes
      };
      addDialog({
        title: transformI18n("resource.scale"),
        props: scaleProps,
        width: "40%",
        draggable: true,
        fullscreen: deviceDetection(),
        closeOnClickModal: false,
        contentRenderer: () => h(scale, { ref: ScaleRef, ...scaleProps }),
        beforeSure: async done => {
          const data = await ScaleRef.value.getData();
          let res;
          if (data) {
            if (params.length > 1 || data.type == 1) {
              const requestBody = {
                deployment_list: params,
                node_scheduler: []
              };
              res = await execCapacity(
                currentEnv,
                data.add_label,
                requestBody,
                params.length > 1 ? data.interval : undefined
              );
            } else {
              let tempData = {
                type: "scale",
                service: {
                  deployment_list: params,
                  node_scheduler: []
                },
                time: "",
                cron: ""
              };
              if (data.type == 2) {
                tempData.time = data.time;
                tempData.cron = "";
              } else if (data.type == 3) {
                tempData.time = "";
                tempData.cron = data.cron;
              }
              res = await execTimeCron(currentEnv, data.add_label, tempData);
            }

            if ((res as any).message == "ok" || res == "ok") {
              message(transformI18n("resource.message.editSuccess"), {
                type: "success"
              });
              done();
              resolve(true);
            } else {
              message((res as any).message, {
                type: "error"
              });
            }
          }
        },
        closeCallBack: () => {
          resolve(true);
        }
      });
    });
  }

  function onReboot(row: any) {
    return new Promise(resove => {
      let currentEnv = "";
      const rowArr = row
        ? [row]
        : tableRef.value.getTableRef().getSelectionRows();
      let params = [];
      const content = rowArr
        .map(row => {
          params.push({
            namespace: row.namespace,
            deployment_name: row.deployment
          });
          currentEnv = row.env;
          return (
            `<div>` +
            `<strong style='margin-right: 5px;'>Env: </strong><i><span style='color: red;'>${row.env}</span></i>&nbsp;&nbsp;` +
            `<strong style='margin-right: 5px;'>Namespace: </strong><i><span style='color: red;'>${row.namespace}</span></i>&nbsp;&nbsp;` +
            `<strong style='margin-right: 5px;'>Deployment: </strong><i><span style='color: red;'>${row.deployment}</span></i>&nbsp;&nbsp;` +
            `</div>`
          );
        })
        .join("<br>");

      const rebootProps = {
        isScale: false,
        content,
        showInterval: params.length > 1,
        showAddLabel: -1
      };
      addDialog({
        title: transformI18n("resource.reboot"),
        width: "40%",
        props: rebootProps,
        draggable: true,
        fullscreen: deviceDetection(),
        closeOnClickModal: false,
        contentRenderer: () => h(scale, { ref: ScaleRef, ...rebootProps }),
        beforeSure: async done => {
          const data = await ScaleRef.value.getData();
          let res;
          if (data) {
            if (params.length > 1 || data.type == 1) {
              const requestBody = params;
              res = await rebootResource(
                currentEnv,
                requestBody,
                params.length > 1 ? data.interval : undefined
              );
            } else {
              let tempData = {
                type: "restart",
                service: {
                  deployment_list: params,
                  node_scheduler: []
                },
                time: "",
                cron: ""
              };
              if (data.type == 2) {
                tempData.time = data.time;
                tempData.cron = "";
              } else if (data.type == 3) {
                tempData.time = "";
                tempData.cron = data.cron;
              }
              res = await execTimeCron(currentEnv, false, tempData);
            }

            console.log(res);

            if ((res as any).message == "ok" || res == "ok") {
              message(transformI18n("resource.message.editSuccess"), {
                type: "success"
              });
              done();
              resove(true);
            } else {
              message((res as any).message, {
                type: "error"
              });
            }
          }
        },
        closeCallBack: () => {
          resove(true);
        }
      });
    });
  }

  function onSelectionCancel() {
    selectedNum.value = 0;
    // 用于多选表格，清空用户的选择
    tableRef.value.getTableRef().clearSelection();
  }

  function handleSelectionChange(val) {
    selectedNum.value = val.length;
    tableRef.value.setAdaptive();
  }

  // 监听 store 中的环境变化
  watch(
    () => searchStore.env,
    newVal => {
      if (newVal && newVal !== queryForm.env) {
        queryForm.env = newVal;
        onEnvChange(newVal);
      }
    }
  );

  onMounted(async () => {
    const [envResult, agentResult] = await Promise.allSettled([
      getEnv(),
      getAgentNames()
    ]);
    if (envResult.status !== "fulfilled") throw envResult.reason;
    envList.value = envResult.value.data;
    syncEnvList.value =
      agentResult.status === "fulfilled" &&
      Array.isArray(agentResult.value.data)
        ? agentResult.value.data.map(String)
        : [];
    if (
      searchStore.env &&
      envList.value.find(item => item[0] == searchStore.env)
    ) {
      queryForm.env = searchStore.env;
    } else if (envList.value.length > 0) {
      queryForm.env = envList.value[0][0];
    }
    // 默认选择第一个env选项。首屏命名空间、最大资源使用日、列表各查一次,同时发出:
    // 这时命名空间、Deployment 筛选本来就是空的,列表不用等前两个(切集群时见 onEnvChange)
    searchStore.setEnv(queryForm.env);
    await Promise.all([loadEnvMeta(queryForm.env), onSearch()]);
  });

  return {
    maxDay,
    envList,
    syncEnvList,
    namespaceList,
    deploymentList,
    onEnvChange,
    onNamespaceChange,
    onDeploymentChange,
    onKeywordChange,
    queryForm,
    selectedNum,
    onSelectionCancel,
    handleSelectionChange,
    loading,
    columns,
    dataList,
    deviceDetection,
    onSearch,
    resetForm,
    openDialog,
    onChangeCapacity,
    onReboot
  };
}
